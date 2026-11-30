"""F64-3c-2 — supplier-bill revaluation against a REAL Postgres."""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tests.integration.test_fx_pg import URL, _TABLES
from tests.integration.test_fx_bill_settlement_pg import (
    _posted_foreign_bill,
    _seed_ap_accounts,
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


async def _seed_unrealised_accounts(db):
    from src.models.account import Account

    entity, contact, bank, ar = await _seed_ap_accounts(db)
    for code, name, category, type_ in (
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


async def _ap_balance(db, entity, as_of: date) -> int:
    from src.models.account import Account
    from src.models.transaction import Posting, Transaction

    ap = (
        await db.execute(
            select(Account).where(
                Account.entity_id == entity.id, Account.code == "2000"
            )
        )
    ).scalar_one()
    total = (
        await db.execute(
            select(
                func.coalesce(
                    func.sum(Posting.credit_amount - Posting.debit_amount), 0
                )
            )
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .where(
                Posting.account_id == ap.id,
                Transaction.status == "posted",
                Transaction.effective_date <= as_of,
            )
        )
    ).scalar_one()
    return int(total)


async def _run(db, entity, rate: str = "0.90"):
    from src.services.bill_fx_revaluation import BillFxRevaluationService

    return await BillFxRevaluationService.run(
        db,
        period_end=PERIOD_END,
        rates={"EUR": rate},
        entity_id=entity.id,
    )


@pytest.mark.asyncio
async def test_the_pair_revalues_ap_at_close_and_reverses_next_day(db) -> None:
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, contact, _, _ = await _seed_unrealised_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)
    assert await _ap_balance(db, entity, PERIOD_END) == 850

    result = await _run(db, entity, "0.90")

    assert len(result.created) == 1
    line = result.created[0]
    assert (line.carrying_base, line.revalued_base, line.fx_difference) == (
        850,
        900,
        50,
    )
    assert await _ap_balance(db, entity, PERIOD_END) == 900
    assert await _ap_balance(db, entity, PERIOD_END + timedelta(days=1)) == 850

    for as_of in (PERIOD_END, date(2026, 2, 1)):
        report = await ReportService.run_tb(
            db,
            ReportRunRequest(
                template_name="trial_balance",
                start_date=date(2026, 1, 1),
                end_date=as_of,
                entity_id=entity.id,
            ),
            entity_id=entity.id,
        )
        assert report.balanced is True

    from src.models.transaction import Transaction

    stored = await db.get(Transaction, bill.id)
    assert stored is not None
    assert (stored.currency, stored.total_amount) == ("EUR", 1000)


@pytest.mark.asyncio
async def test_the_cash_basis_view_ignores_the_bill_pair(db) -> None:
    from src.services.cash_basis import CashBasisService

    entity, contact, _, _ = await _seed_unrealised_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)
    await _run(db, entity, "0.90")

    result = await CashBasisService.recognise(
        db, entity, PERIOD_END + timedelta(days=1)
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    ap_docs = [d for d in result.documents if d.side == "AP"]
    assert [d.transaction_id for d in ap_docs] == [bill.id]
    assert ap_docs[0].outstanding == ap_docs[0].gross


@pytest.mark.asyncio
async def test_settling_on_the_period_end_is_refused_on_real_postgres(db) -> None:
    from src.services.bill_settlement import (
        BillSettlementError,
        BillSettlementService,
    )
    from src.validators.transaction import BillSettle

    entity, contact, _, _ = await _seed_unrealised_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)
    await _run(db, entity, "0.90")

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            db,
            bill.id,
            BillSettle(
                settled_on=PERIOD_END,
                amount_base=820,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "fx_settlement_after_revaluation"
    assert refused.value.status_code == 409


@pytest.mark.asyncio
async def test_settling_on_the_reversal_day_realises_the_original_ap(db) -> None:
    from src.services.bill_settlement import BillSettlementService
    from src.validators.transaction import BillSettle

    entity, contact, _, _ = await _seed_unrealised_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)
    await _run(db, entity, "0.90")

    settlement = await BillSettlementService.settle_bill(
        db,
        bill.id,
        BillSettle(
            settled_on=PERIOD_END + timedelta(days=1),
            amount_base=820,
            bank_account_code="1010",
        ),
    )
    assert settlement.ap_base == 850
    assert settlement.fx_difference == 30
