"""F64-3b-2 — supplier-bill settlement differences against a REAL Postgres.

Skipped unless ``CASH_BASIS_TEST_DATABASE_URL`` names a scratch database
(schema-only clone; migrations through 045). Proves the AP gain and loss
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

from tests.integration.test_fx_pg import URL, _TABLES, _seed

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


async def _seed_ap_accounts(db):
    from src.models.account import Account

    entity, contact, bank, ar = await _seed(db)
    rows = [
        Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code="2000",
            name="Accounts Payable",
            category="Liability",
            type="CurrentLiability",
            is_active=True,
        ),
        Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code="5000",
            name="Office Costs",
            category="Expense",
            type="Expense",
            is_active=True,
        ),
        Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code="4900",
            name="Exchange Gain (realised)",
            category="Revenue",
            type="Revenue",
            is_active=True,
        ),
        Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code="5900",
            name="Exchange Loss (realised)",
            category="Expense",
            type="Expense",
            is_active=True,
        ),
    ]
    db.add_all(rows)
    await db.commit()
    return entity, contact, bank, ar


async def _posted_foreign_bill(db, entity, contact):
    from src.models.account import Account
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    accounts = {
        a.code: a
        for a in (await db.execute(select(Account))).scalars().all()
    }
    bill = await TransactionService.create_transaction(
        db,
        TransactionCreate(
            description="Bill INV-EUR-1 from Nordlicht GmbH",
            contact_id=contact.id,
            currency="EUR",
            effective_date=date(2026, 1, 5),
            document_reference="INV-EUR-1",
            counterparty_required=True,
            postings=[
                PostingCreate(
                    account_id=accounts["5000"].id,
                    debit_amount=1000,
                    description="Consulting",
                ),
                PostingCreate(
                    account_id=accounts["2000"].id,
                    credit_amount=1000,
                    description="Bill INV-EUR-1",
                ),
            ],
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=entity.id,
        rate_e8=85000000,
        document_total=1000,
    )
    await TransactionService.post_transaction(db, bill.id, entity_id=entity.id)
    return bill


async def _settle_bill(db, bill, amount_base):
    from src.services.bill_settlement import BillSettlementService
    from src.validators.transaction import BillSettle

    return await BillSettlementService.settle_bill(
        db,
        bill.id,
        BillSettle(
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
async def test_a_bill_gain_settlement_on_real_postgres(db) -> None:
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, contact, _, _ = await _seed_ap_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)

    settlement = await _settle_bill(db, bill, 820)
    assert (settlement.amount_base, settlement.ap_base, settlement.fx_difference) == (
        820,
        850,
        30,
    )
    assert await _posting_map(db, settlement.payment_transaction_id) == {
        "2000": 850,
        "1010": -820,
        "4900": -30,
    }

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
async def test_a_bill_loss_settlement_on_real_postgres(db) -> None:
    entity, contact, _, _ = await _seed_ap_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)

    settlement = await _settle_bill(db, bill, 880)
    assert settlement.fx_difference == -30
    assert await _posting_map(db, settlement.payment_transaction_id) == {
        "2000": 850,
        "5900": 30,
        "1010": -880,
    }


@pytest.mark.asyncio
async def test_settling_a_bill_twice_is_refused_on_real_postgres(db) -> None:
    from src.services.bill_settlement import BillSettlementError

    entity, contact, _, _ = await _seed_ap_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)
    await _settle_bill(db, bill, 820)

    with pytest.raises(BillSettlementError) as refused:
        await _settle_bill(db, bill, 820)
    assert refused.value.error_type == "bill_already_settled"
    assert refused.value.status_code == 409


@pytest.mark.asyncio
async def test_the_cash_basis_view_pins_the_bill_payment_on_real_postgres(
    db,
) -> None:
    from src.services.cash_basis import CashBasisService

    entity, contact, _, _ = await _seed_ap_accounts(db)
    bill = await _posted_foreign_bill(db, entity, contact)
    settlement = await _settle_bill(db, bill, 820)

    result = await CashBasisService.recognise(db, entity, date(2026, 12, 31))

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    bill_doc = next(d for d in result.documents if d.transaction_id == bill.id)
    assert bill_doc.outstanding == 0
    fx = [r for r in result.recognitions if r.source == "fx_realised"]
    assert [(r.account.code, r.amount) for r in fx] == [("4900", 30)]
    assert all(r.date == settlement.settled_on for r in fx)
