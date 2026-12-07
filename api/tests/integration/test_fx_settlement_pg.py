"""F64-3b — settlement differences against a REAL Postgres.

Skipped unless ``CASH_BASIS_TEST_DATABASE_URL`` names a scratch database
(schema-only clone; migrations through 042). Proves the gain and loss
journals, the trial balance, the stored allocation and the cash-basis pin.
"""

from __future__ import annotations

import os
import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import select, text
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
    gain = Account(
        id=uuid.uuid4(),
        entity_id=entity.id,
        code="4900",
        name="Exchange Gain (realised)",
        category="Revenue",
        type="Revenue",
        is_active=True,
    )
    loss = Account(
        id=uuid.uuid4(),
        entity_id=entity.id,
        code="5900",
        name="Exchange Loss (realised)",
        category="Expense",
        type="Expense",
        is_active=True,
    )
    db.add_all([gain, loss])
    await db.commit()
    return entity, contact, bank, ar, gain, loss


async def _issued_invoice(db, entity, contact):
    from src.models.invoice import Invoice
    from src.services.invoice_service import InvoiceService

    created = await _issue_eur_invoice(db, entity, contact)
    outcome = await InvoiceService.approve_invoice(db, created.id, None, system_reason="test")
    assert outcome["status"] == "posted"
    invoice = await db.get(Invoice, created.id)
    invoice.status = "sent"
    await db.commit()
    return invoice


async def _settle(db, invoice, amount_base):
    from src.services.invoice_service import InvoiceService
    from src.validators.invoice import InvoiceSettle

    return await InvoiceService.settle_invoice(
        db,
        invoice.id,
        InvoiceSettle(
            settled_on=date(2026, 2, 10),
            amount_base=amount_base,
            bank_account_code="1010",
        ),
    )


async def _posting_map(db, transaction_id):
    from src.models.account import Account
    from src.models.transaction import Posting

    rows = (
        await db.execute(
            select(Posting).where(Posting.transaction_id == transaction_id)
        )
    ).scalars().all()
    accounts = {
        a.id: a.code for a in (await db.execute(select(Account))).scalars().all()
    }
    signed: dict[str, int] = {}
    for row in rows:
        signed[accounts[row.account_id]] = (
            signed.get(accounts[row.account_id], 0)
            + row.debit_amount
            - row.credit_amount
        )
    return signed


@pytest.mark.asyncio
async def test_a_gain_settlement_on_real_postgres(db) -> None:
    from src.models.invoice import Invoice
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, contact, _, _, _, _ = await _seed_fx_accounts(db)
    invoice = await _issued_invoice(db, entity, contact)

    settlement = await _settle(db, invoice, 1050)
    assert (settlement.amount_base, settlement.ar_base, settlement.fx_difference) == (
        1050,
        1020,
        30,
    )
    assert await _posting_map(db, settlement.transaction_id) == {
        "1010": 1050,
        "1100": -1020,
        "4900": -30,
    }

    stored = await db.get(Invoice, invoice.id)
    assert stored.status == "paid"
    assert (stored.subtotal, stored.vat_total, stored.total) == (
        1000,
        200,
        1200,
    )

    report = await ReportService.run_tb(
        db,
        ReportRunRequest(
            template_name="trial_balance",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            entity_id=entity.id,
        ),
        entity_id=entity.id,
    )
    assert report.balanced is True


@pytest.mark.asyncio
async def test_a_loss_settlement_on_real_postgres(db) -> None:
    entity, contact, _, _, _, _ = await _seed_fx_accounts(db)
    invoice = await _issued_invoice(db, entity, contact)

    settlement = await _settle(db, invoice, 990)
    assert settlement.fx_difference == -30
    assert await _posting_map(db, settlement.transaction_id) == {
        "1010": 990,
        "1100": -1020,
        "5900": 30,
    }


@pytest.mark.asyncio
async def test_the_cash_basis_view_pins_the_receipt_on_real_postgres(db) -> None:
    from src.services.cash_basis import CashBasisService

    entity, contact, _, _, _, _ = await _seed_fx_accounts(db)
    invoice = await _issued_invoice(db, entity, contact)
    settlement = await _settle(db, invoice, 1050)

    result = await CashBasisService.recognise(db, entity, date(2026, 3, 31))

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    assert result.documents[0].outstanding == 0
    revenue = sum(
        r.amount for r in result.recognitions if r.account.category == "Revenue"
    )
    assert revenue == 880
    fx = [r for r in result.recognitions if r.source == "fx_realised"]
    assert [(r.account.code, r.amount) for r in fx] == [("4900", 30)]
    assert all(r.date == settlement.settled_on for r in fx)


@pytest.mark.asyncio
async def test_settling_twice_is_refused_on_real_postgres(db) -> None:
    from src.services.invoice_service import InvoiceServiceError
    from src.validators.invoice import InvoiceSettle

    entity, contact, _, _, _, _ = await _seed_fx_accounts(db)
    invoice = await _issued_invoice(db, entity, contact)
    await _settle(db, invoice, 1050)

    with pytest.raises(InvoiceServiceError) as refused:
        await _settle(db, invoice, 1060)
    assert refused.value.status_code == 409
    assert refused.value.error_type == "invoice_already_settled"
