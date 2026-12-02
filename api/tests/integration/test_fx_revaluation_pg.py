"""F64-3c — period-end revaluation against a REAL Postgres."""

from __future__ import annotations

import os
import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_fx_pg import (
    URL,
    _TABLES,
    _issue_eur_invoice,
    _seed,
)

pytestmark = pytest.mark.skipif(
    not URL,
    reason="CASH_BASIS_TEST_DATABASE_URL is not set (needs a scratch Postgres)",
)

PERIOD_END = date(2026, 1, 31)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        existing = await session.scalar(text("select count(*) from entities"))
        if existing and os.environ.get("CASH_BASIS_ALLOW_NONEMPTY") != "1":
            raise RuntimeError(
                "refusing to run against a database that holds entities: point "
                "CASH_BASIS_TEST_DATABASE_URL at a schema-only scratch clone"
            )
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
        yield session
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
    await engine.dispose()


async def _seed_fx_accounts(db):
    from src.models.account import Account

    entity, contact, bank, ar = await _seed(db)
    for code, name, category, type_ in (
        ("4900", "Exchange Gain (realised)", "Revenue", "Revenue"),
        ("5900", "Exchange Loss (realised)", "Expense", "Expense"),
        ("4910", "Exchange Gain (unrealised)", "Revenue", "Revenue"),
        ("5910", "Exchange Loss (unrealised)", "Expense", "Expense"),
    ):
        db.add(
            Account(
                id=uuid.uuid4(),
                entity_id=entity.id,
                code=code,
                name=name,
                category=category,
                type=type_,
                is_active=True,
            )
        )
    await db.commit()
    return entity, contact, bank, ar


async def _issued_invoice(db, entity, contact):
    from src.models.invoice import Invoice
    from src.services.invoice_service import InvoiceService

    created = await _issue_eur_invoice(db, entity, contact)
    outcome = await InvoiceService.approve_invoice(db, created.id, None)
    assert outcome["status"] == "posted"
    invoice = await db.get(Invoice, created.id)
    invoice.status = "sent"
    await db.commit()
    return invoice


async def _ar_balance(db, entity, as_of: date) -> int:
    from src.models.account import Account
    from src.models.transaction import Posting, Transaction

    ar = (
        await db.execute(
            select(Account).where(
                Account.entity_id == entity.id, Account.code == "1100"
            )
        )
    ).scalar_one()
    total = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(Posting.debit_amount - Posting.credit_amount), 0
                )
            )
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == ar.id,
                Transaction.status == "posted",
                Transaction.effective_date <= as_of,
            )
        )
    ).scalar_one()
    return int(total)


@pytest.mark.asyncio
async def test_the_pair_revalues_at_close_and_reverses_next_day(db) -> None:
    from src.models.fx_revaluation import FxRevaluation
    from src.services.fx_revaluation import FxRevaluationService
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, contact, _, _ = await _seed_fx_accounts(db)
    invoice = await _issued_invoice(db, entity, contact)

    result = await FxRevaluationService.run(
        db,
        period_end=PERIOD_END,
        rates={"EUR": "0.90"},
        entity_id=entity.id,
    )
    line = result.created[0]
    assert (line.carrying_base, line.revalued_base, line.fx_difference) == (
        1020,
        1080,
        60,
    )

    assert await _ar_balance(db, entity, PERIOD_END) == 1080
    assert await _ar_balance(db, entity, date(2026, 2, 1)) == 1020

    report = await ReportService.run_tb(
        db,
        ReportRunRequest(
            template_name="trial_balance",
            start_date=date(2026, 1, 1),
            end_date=PERIOD_END,
            entity_id=entity.id,
        ),
        entity_id=entity.id,
    )
    assert report.balanced is True

    row = (
        await db.execute(
            select(FxRevaluation).where(FxRevaluation.invoice_id == invoice.id)
        )
    ).scalar_one()
    assert (row.carrying_base, row.revalued_base, row.fx_difference) == (
        1020,
        1080,
        60,
    )


@pytest.mark.asyncio
async def test_the_cash_basis_view_ignores_the_unrealised_pair(db) -> None:
    from src.services.cash_basis import CashBasisService
    from src.services.fx_revaluation import FxRevaluationService

    entity, contact, _, _ = await _seed_fx_accounts(db)
    await _issued_invoice(db, entity, contact)
    await FxRevaluationService.run(
        db,
        period_end=PERIOD_END,
        rates={"EUR": "0.90"},
        entity_id=entity.id,
    )

    result = await CashBasisService.recognise(db, entity, date(2026, 3, 31))

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    assert result.recognitions == []


@pytest.mark.asyncio
async def test_settlement_respects_the_revaluation_date(db) -> None:
    from src.services.fx_revaluation import FxRevaluationService
    from src.services.invoice_service import InvoiceService, InvoiceServiceError
    from src.validators.invoice import InvoiceSettle

    entity, contact, _, _ = await _seed_fx_accounts(db)
    invoice = await _issued_invoice(db, entity, contact)
    await FxRevaluationService.run(
        db,
        period_end=PERIOD_END,
        rates={"EUR": "0.90"},
        entity_id=entity.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            db,
            invoice.id,
            InvoiceSettle(
                settled_on=PERIOD_END,
                amount_document=1200,
                amount_base=1080,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "fx_settlement_after_revaluation"

    settlement = await InvoiceService.settle_invoice(
        db,
        invoice.id,
        InvoiceSettle(
            settled_on=date(2026, 2, 3),
            amount_document=1200,
            amount_base=1050,
            bank_account_code="1010",
        ),
    )
    assert settlement.ar_base == 1020
    assert settlement.fx_difference == 30
