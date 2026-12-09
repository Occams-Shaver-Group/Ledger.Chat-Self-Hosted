"""P0 — settling migrated opening AR/AP items on REAL Postgres.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database. The
fixture seeds fresh entities and deletes only the rows those entities own, so
this file can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_opening_item_settlement_pg.py -q

No mocks: the tests drive ``OpeningItemService.settle_item`` over the
migrated schema and read the resulting journals and balances with SQL. They
prove the four cash directions, the ageing effect, the AR/AP parity the
verify service computes from the batch's own journals, every refusal (which
must leave no journal and no balance change), and the idempotent replay.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.migration import (
    MigrationBatch,
    OpeningItem,
    OpeningItemSettlement,
)
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.services.migration_verify_service import MigrationVerifyService
from src.services.migration_batch_service import MigrationBatchService
from src.services.opening_item_service import OpeningItemError, OpeningItemService
from src.services.report_service import ReportService
from src.validators.migration import (
    MigrationBatchCreate,
    OpeningItemCreate,
    OpeningItemSettleRequest,
)
from src.validators.report import ReportRunRequest

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")
API_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

T0 = date(2026, 3, 31)
DUE = date(2026, 4, 30)
CASH_DATE = date(2026, 4, 15)

AR_INVOICE = 500_000
AR_CREDIT = 50_000
AP_BILL = 200_000
AP_CREDIT = 30_000
BANK_WITHDRAWAL = 120_000

BANK_CODE = "1200"


# ---------------------------------------------------------------------------
# Fixture — a session on the scratch DB, cleaned after each test
# ---------------------------------------------------------------------------


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    """Delete the rows one seeded entity owns, child tables first."""
    params = {"entity_id": entity_id}
    # Settlements reference transactions RESTRICT and opening_items CASCADE;
    # delete them explicitly so the transaction delete below is unblocked.
    await db.execute(
        text(
            "delete from opening_item_settlements "
            "where entity_id = :entity_id"
        ),
        params,
    )
    await db.execute(
        text(
            "delete from approval_steps where approval_request_id in "
            "(select id from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id))"
        ),
        params,
    )
    await db.execute(
        text(
            "delete from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from opening_items where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from invoices where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from transactions where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from migration_batches where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from contacts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from entities where id = :entity_id"), params
    )


@pytest_asyncio.fixture
async def db():
    """A session on the scratch database with per-test cleanup."""
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        session.info["settle_entities"] = []
        session.info["settle_users"] = []
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["settle_entities"]):
            await _cleanup_entity(session, entity_id)
        for user_id in session.info["settle_users"]:
            await session.execute(
                text("delete from users where id = :user_id"),
                {"user_id": user_id},
            )
        await session.commit()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _make_account(
    db,
    entity_id: uuid.UUID,
    code: str,
    name: str,
    category: str,
    type_: str,
    *,
    active: bool = True,
) -> Account:
    row = Account(
        id=uuid.uuid4(),
        entity_id=entity_id,
        code=code,
        name=name,
        category=category,
        type=type_,
        is_active=active,
    )
    db.add(row)
    return row


async def _seed(db) -> SimpleNamespace:
    """One accrual entity with the control, clearing and bank accounts."""
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"opening-settle-{suffix}@example.com",
        hashed_password="x",
        display_name="Settlement Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    db.info["settle_users"].append(user.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"Opening Settle {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=user.id,
        is_active=True,
    )
    db.add(entity)
    db.info["settle_entities"].append(entity.id)
    await db.flush()

    accounts = {
        "1100": await _make_account(
            db, entity.id, "1100", "Trade Debtors", "Asset", "CurrentAsset"
        ),
        "1200": await _make_account(
            db, entity.id, BANK_CODE, "Bank Current Account", "Asset", "Bank"
        ),
        "1210": await _make_account(
            db,
            entity.id,
            "1210",
            "Old Bank Account",
            "Asset",
            "Bank",
            active=False,
        ),
        "1220": await _make_account(
            db, entity.id, "1220", "Second Bank Account", "Asset", "Bank"
        ),
        "2000": await _make_account(
            db,
            entity.id,
            "2000",
            "Trade Creditors",
            "Liability",
            "CurrentLiability",
        ),
        "3000": await _make_account(
            db, entity.id, "3000", "Retained Earnings", "Equity", "Equity"
        ),
        "3200": await _make_account(
            db,
            entity.id,
            "3200",
            "Opening Balance Clearing",
            "Equity",
            "Equity",
        ),
    }

    contact = Contact(
        id=uuid.uuid4(),
        entity_id=entity.id,
        type="both",
        name=f"Counterparty {suffix}",
        email=f"counterparty-{suffix}@example.com",
        country="GB",
        currency="GBP",
    )
    db.add(contact)
    await db.commit()

    return SimpleNamespace(
        user=user,
        entity=entity,
        accounts=accounts,
        contact=contact,
    )


async def _seed_other_entity(
    db, owner: User, *, suffix: str | None = None
) -> SimpleNamespace:
    """A second company with its own bank account (the foreign-book cases)."""
    suffix = suffix or uuid.uuid4().hex[:10]
    entity = Entity(
        id=uuid.uuid4(),
        name=f"Other Book {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=owner.id,
        is_active=True,
    )
    db.add(entity)
    db.info["settle_entities"].append(entity.id)
    await db.flush()

    accounts = {
        "1200": await _make_account(
            db, entity.id, BANK_CODE, "Other Bank", "Asset", "Bank"
        ),
    }
    await db.commit()
    return SimpleNamespace(entity=entity, accounts=accounts)


async def _batch(
    db,
    seed: SimpleNamespace,
    *,
    posted: bool = True,
) -> MigrationBatch:
    """Create a cutover batch, and commit it unless a staged one is wanted."""
    batch = await OpeningItemService.create_batch(
        db,
        MigrationBatchCreate(
            entity_id=seed.entity.id,
            source_platform="sage",
            cutover_date=T0,
            currency="GBP",
            clearing_account_code="3200",
            idempotency_key=uuid.uuid4(),
            tax_basis="accrual",
        ),
    )
    await db.commit()
    if posted:
        batch.status = "posted"
        batch.posted_at = datetime.now(timezone.utc)
        await db.commit()
    return batch


def _item_data(
    seed: SimpleNamespace,
    kind: str,
    *,
    external_id: str,
    amount_minor: int,
    document_reference: str | None = None,
    bank_account_code: str | None = None,
) -> OpeningItemCreate:
    values = {
        "kind": kind,
        "source_system": "sage",
        "external_id": external_id,
        "issue_date": T0,
        "currency": "GBP",
        "amount_minor": amount_minor,
    }
    if kind in ("ar_invoice", "ar_credit", "ap_bill", "ap_credit"):
        values.update(
            contact_id=seed.contact.id,
            document_reference=document_reference,
            due_date=DUE,
            tax_code="20%",
            tax_amount_minor=0,
        )
    else:
        values["bank_account_code"] = bank_account_code or BANK_CODE
    return OpeningItemCreate(**values)


async def _post(
    db,
    batch: MigrationBatch,
    seed: SimpleNamespace,
    kind: str,
    *,
    external_id: str,
    amount_minor: int,
    document_reference: str | None = None,
    bank_account_code: str | None = None,
) -> OpeningItem:
    return await OpeningItemService.post_item(
        db,
        batch,
        _item_data(
            seed,
            kind,
            external_id=external_id,
            amount_minor=amount_minor,
            document_reference=document_reference,
            bank_account_code=bank_account_code,
        ),
        user_id=seed.user.id,
        skip_approval=True,
    )


async def _settle(
    db,
    item: OpeningItem,
    seed: SimpleNamespace,
    *,
    amount_minor: int,
    idempotency_key: uuid.UUID | None = None,
    settled_on: date = CASH_DATE,
    bank_account_id: uuid.UUID | None = None,
    reference: str | None = None,
    user_id: uuid.UUID | None | object = ...,
    entity_id: uuid.UUID | None = None,
):
    data = OpeningItemSettleRequest(
        bank_account_id=bank_account_id or seed.accounts[BANK_CODE].id,
        amount_minor=amount_minor,
        settled_on=settled_on,
        idempotency_key=idempotency_key or uuid.uuid4(),
        reference=reference,
    )
    actor = seed.user.id if user_id is ... else user_id
    return await OpeningItemService.settle_item(
        db, item.id, data, actor, entity_id=entity_id
    )


async def _balance_clearing(
    db,
    seed: SimpleNamespace,
    batch: MigrationBatch,
    *,
    item_clearing_net: int,
) -> Transaction:
    """Post the TB leg that zeroes the clearing balance the items created.

    A real cutover's opening TB balances every opening journal through the
    clearing account. The settlement tests are about the sub-ledger, so this
    helper posts only the offsetting clearing/equity leg the item set needs —
    enough for the verify report to prove the whole cutover, not just AR/AP
    parity.
    """
    transaction = Transaction(
        id=uuid.uuid4(),
        entity_id=seed.entity.id,
        migration_batch_id=batch.id,
        reference=f"MIG-TB-{uuid.uuid4().hex[:6]}",
        description="Opening trial balance",
        status="posted",
        effective_date=T0,
        currency="GBP",
        total_amount=0,
    )
    db.add(transaction)
    await db.flush()

    clearing = seed.accounts["3200"]
    equity = seed.accounts["3000"]
    if item_clearing_net < 0:
        amount = -item_clearing_net
        legs = [(clearing, amount, 0), (equity, 0, amount)]
    else:
        amount = item_clearing_net
        legs = [(equity, amount, 0), (clearing, 0, amount)]
    for account, debit, credit in legs:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=transaction.id,
                account_id=account.id,
                debit_amount=debit,
                credit_amount=credit,
            )
        )
    await db.commit()
    return transaction


# ---------------------------------------------------------------------------
# Read helpers
# ---------------------------------------------------------------------------


async def _journal(db, settlement: OpeningItemSettlement):
    transaction = await db.get(Transaction, settlement.transaction_id)
    postings = list(
        (
            await db.execute(
                select(Posting).where(
                    Posting.transaction_id == settlement.transaction_id
                )
            )
        ).scalars().all()
    )
    return transaction, postings


def _leg_set(postings: list[Posting]) -> set[tuple[uuid.UUID, int, int]]:
    return {
        (posting.account_id, posting.debit_amount, posting.credit_amount)
        for posting in postings
    }


def _assert_balanced(postings: list[Posting], amount: int) -> None:
    assert sum(posting.debit_amount for posting in postings) == amount
    assert sum(posting.credit_amount for posting in postings) == amount
    assert len(postings) == 2


async def _settlement_count(db, item_id: uuid.UUID) -> int:
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(OpeningItemSettlement)
                .where(OpeningItemSettlement.opening_item_id == item_id)
            )
        ).scalar_one()
    )


async def _key_journal_count(db, key: uuid.UUID) -> int:
    return int(
        (
            await db.execute(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.idempotency_key == key)
            )
        ).scalar_one()
    )


def _request(template: str, end_date: date, entity_id: uuid.UUID):
    return ReportRunRequest(
        template_name=template,
        start_date=date(2026, 1, 1),
        end_date=end_date,
        entity_id=entity_id,
    )


async def _ar(db, entity_id: uuid.UUID, end_date: date = DUE):
    return await ReportService.run_ar_aging(
        db, _request("aged_ar", end_date, entity_id), entity_id=entity_id
    )


async def _ap(db, entity_id: uuid.UUID, end_date: date = DUE):
    return await ReportService.run_ap_aging(
        db, _request("aged_ap", end_date, entity_id), entity_id=entity_id
    )


# ---------------------------------------------------------------------------
# 1. AR invoice — a full receipt clears the item and keeps parity at zero
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ar_invoice_full_receipt_clears_the_item_and_parity(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    await _balance_clearing(
        db, seed, batch, item_clearing_net=-AR_INVOICE
    )
    key = uuid.uuid4()

    result = await _settle(
        db, item, seed, amount_minor=AR_INVOICE, idempotency_key=key
    )

    # --- The settlement row and the item's new position ---
    assert result.opening_item_id == item.id
    assert result.entity_id == seed.entity.id
    assert result.amount_minor == AR_INVOICE
    assert result.settled_on == CASH_DATE
    assert result.outstanding_minor == 0
    assert result.status == "settled"
    assert result.created_by == seed.user.id

    await db.refresh(item)
    assert item.status == "settled"
    assert item.outstanding_minor == 0

    # --- A real, posted, balanced journal: Dr bank / Cr AR ---
    transaction, postings = await _journal(db, (await db.get(OpeningItemSettlement, result.id)))
    assert transaction.status == "posted"
    assert transaction.entity_id == seed.entity.id
    assert transaction.migration_batch_id == batch.id
    assert transaction.contact_id == seed.contact.id
    assert transaction.document_reference == "INV-MIG-0001"
    assert transaction.effective_date == CASH_DATE
    assert transaction.idempotency_key == key
    assert _leg_set(postings) == {
        (seed.accounts[BANK_CODE].id, AR_INVOICE, 0),
        (seed.accounts["1100"].id, 0, AR_INVOICE),
    }
    _assert_balanced(postings, AR_INVOICE)

    # --- The ageing report drops the settled item ---
    ar = await _ar(db, seed.entity.id, CASH_DATE)
    assert all(line.opening_item_id != item.id for line in ar.lines)
    assert ar.total_outstanding == 0

    # --- The cutover still proves itself against open items ---
    report = await MigrationVerifyService.verify(db, batch)
    assert report.ar_control_balance == 0
    assert report.ar_opening_net == 0
    assert report.ar_parity == 0
    assert report.ap_parity == 0
    assert report.ok is True


@pytest.mark.asyncio
async def test_a_committed_settlement_is_mirrored_after_the_db_commit(db) -> None:
    """The settlement journal must reach Formance, not only Postgres."""
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-MIRROR",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIRROR",
    )
    await _balance_clearing(db, seed, batch, item_clearing_net=-AR_INVOICE)

    with patch.object(
        MigrationBatchService,
        "_mirror_transactions",
        AsyncMock(),
    ) as mirror:
        result = await _settle(db, item, seed, amount_minor=AR_INVOICE)

    mirror.assert_awaited_once()
    args = mirror.await_args.args
    assert args[1] == [result.transaction_id]
    assert args[2] == seed.entity.id


# ---------------------------------------------------------------------------
# 2. AP bill — partial, then final payment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ap_bill_partial_then_final_payment(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ap_bill",
        external_id="AP-0001",
        amount_minor=AP_BILL,
        document_reference="BILL-MIG-0001",
    )
    await _balance_clearing(db, seed, batch, item_clearing_net=AP_BILL)

    first = await _settle(db, item, seed, amount_minor=80_000)

    await db.refresh(item)
    assert item.status == "open"
    assert item.outstanding_minor == 120_000
    assert first.status == "open"
    assert first.outstanding_minor == 120_000

    first_tx, first_postings = await _journal(
        db, await db.get(OpeningItemSettlement, first.id)
    )
    assert _leg_set(first_postings) == {
        (seed.accounts["2000"].id, 80_000, 0),
        (seed.accounts[BANK_CODE].id, 0, 80_000),
    }
    _assert_balanced(first_postings, 80_000)
    assert first_tx.status == "posted"

    # The ageing report shows the same item, smaller — not a payment line.
    ap = await _ap(db, seed.entity.id, CASH_DATE)
    opening_lines = [
        line for line in ap.lines if line.opening_item_id == item.id
    ]
    assert len(opening_lines) == 1
    assert opening_lines[0].outstanding == 120_000
    assert ap.total_outstanding == 120_000

    # A partial settlement still proves the cutover.
    assert (await MigrationVerifyService.verify(db, batch)).ap_parity == 0

    second = await _settle(db, item, seed, amount_minor=120_000)

    await db.refresh(item)
    assert item.status == "settled"
    assert item.outstanding_minor == 0
    assert second.status == "settled"
    assert second.outstanding_minor == 0

    second_tx, second_postings = await _journal(
        db, await db.get(OpeningItemSettlement, second.id)
    )
    assert _leg_set(second_postings) == {
        (seed.accounts["2000"].id, 120_000, 0),
        (seed.accounts[BANK_CODE].id, 0, 120_000),
    }
    _assert_balanced(second_postings, 120_000)
    assert second_tx.status == "posted"

    ap_after = await _ap(db, seed.entity.id, CASH_DATE)
    assert ap_after.total_outstanding == 0
    assert all(line.opening_item_id != item.id for line in ap_after.lines)

    report = await MigrationVerifyService.verify(db, batch)
    assert report.ap_control_balance == 0
    assert report.ap_opening_net == 0
    assert report.ap_parity == 0
    assert report.ok is True

    assert await _settlement_count(db, item.id) == 2


# ---------------------------------------------------------------------------
# 3. Credits — the refund directions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ar_credit_and_ap_credit_directions(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    ar_credit = await _post(
        db,
        batch,
        seed,
        "ar_credit",
        external_id="AR-CN-0001",
        amount_minor=AR_CREDIT,
        document_reference="CN-MIG-0001",
    )
    ap_credit = await _post(
        db,
        batch,
        seed,
        "ap_credit",
        external_id="AP-CN-0001",
        amount_minor=AP_CREDIT,
        document_reference="CN-AP-MIG-0001",
    )
    # ar_credit debits the clearing account; ap_credit credits it.
    await _balance_clearing(
        db, seed, batch, item_clearing_net=AR_CREDIT - AP_CREDIT
    )

    ar_result = await _settle(db, ar_credit, seed, amount_minor=AR_CREDIT)
    ar_tx, ar_postings = await _journal(
        db, await db.get(OpeningItemSettlement, ar_result.id)
    )
    # A refund paid on an AR credit: Dr AR / Cr bank.
    assert _leg_set(ar_postings) == {
        (seed.accounts["1100"].id, AR_CREDIT, 0),
        (seed.accounts[BANK_CODE].id, 0, AR_CREDIT),
    }
    _assert_balanced(ar_postings, AR_CREDIT)
    assert ar_tx.status == "posted"
    assert ar_result.status == "settled"

    ap_result = await _settle(db, ap_credit, seed, amount_minor=AP_CREDIT)
    ap_tx, ap_postings = await _journal(
        db, await db.get(OpeningItemSettlement, ap_result.id)
    )
    # A refund received on an AP credit: Dr bank / Cr AP.
    assert _leg_set(ap_postings) == {
        (seed.accounts[BANK_CODE].id, AP_CREDIT, 0),
        (seed.accounts["2000"].id, 0, AP_CREDIT),
    }
    _assert_balanced(ap_postings, AP_CREDIT)
    assert ap_tx.status == "posted"
    assert ap_result.status == "settled"

    ar = await _ar(db, seed.entity.id, CASH_DATE)
    ap = await _ap(db, seed.entity.id, CASH_DATE)
    assert ar.total_outstanding == 0
    assert ap.total_outstanding == 0

    report = await MigrationVerifyService.verify(db, batch)
    assert report.ar_control_balance == 0
    assert report.ar_opening_net == 0
    assert report.ar_parity == 0
    assert report.ap_control_balance == 0
    assert report.ap_opening_net == 0
    assert report.ap_parity == 0
    assert report.ok is True


# ---------------------------------------------------------------------------
# 4. Refusals — no journal, no balance change
# ---------------------------------------------------------------------------


async def _assert_refused(
    db,
    item: OpeningItem,
    seed: SimpleNamespace,
    *,
    error_type: str,
    amount_minor: int,
    user_id: uuid.UUID | None | object = ...,
    entity_id: uuid.UUID | None = None,
    bank_account_id: uuid.UUID | None = None,
    reference: str | None = None,
) -> None:
    """Call a settlement that must refuse, then prove nothing moved."""
    key = uuid.uuid4()
    # Capture the id before any rollback: rollback expires ORM instances,
    # and touching an expired attribute in async SQLAlchemy is MissingGreenlet.
    item_id = item.id
    before_outstanding = (
        await db.execute(
            select(OpeningItem.outstanding_minor).where(
                OpeningItem.id == item_id
            )
        )
    ).scalar_one()
    before_status = (
        await db.execute(
            select(OpeningItem.status).where(OpeningItem.id == item_id)
        )
    ).scalar_one()
    before_settlements = await _settlement_count(db, item_id)
    before_journals = await _key_journal_count(db, key)

    with pytest.raises(OpeningItemError) as exc:
        await _settle(
            db,
            item,
            seed,
            amount_minor=amount_minor,
            idempotency_key=key,
            user_id=user_id,
            entity_id=entity_id,
            bank_account_id=bank_account_id,
            reference=reference,
        )

    assert exc.value.error_type == error_type
    # End the read transaction (and release the row lock) WITHOUT expiring
    # the seeded instances: a refusal wrote nothing, so commit is a no-op
    # transaction end, while rollback would expire every ORM attribute.
    await db.commit()

    outstanding = (
        await db.execute(
            select(OpeningItem.outstanding_minor).where(
                OpeningItem.id == item_id
            )
        )
    ).scalar_one()
    status = (
        await db.execute(
            select(OpeningItem.status).where(OpeningItem.id == item_id)
        )
    ).scalar_one()
    assert outstanding == before_outstanding
    assert status == before_status
    assert await _settlement_count(db, item_id) == before_settlements
    assert await _key_journal_count(db, key) == before_journals == 0


@pytest.mark.asyncio
async def test_overpayment_is_refused_without_a_journal(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )

    await _assert_refused(
        db,
        item,
        seed,
        error_type="amount_exceeds_outstanding",
        amount_minor=AR_INVOICE + 1,
    )


@pytest.mark.asyncio
async def test_a_foreign_scope_sees_the_same_404_as_a_missing_item(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    other = await _seed_other_entity(db, seed.user)

    await _assert_refused(
        db,
        item,
        seed,
        error_type="not_found",
        amount_minor=1_000,
        entity_id=other.entity.id,
    )

    # A missing id answers the same typed 404, never a different error.
    with pytest.raises(OpeningItemError) as exc:
        await OpeningItemService.settle_item(
            db,
            uuid.uuid4(),
            OpeningItemSettleRequest(
                bank_account_id=seed.accounts[BANK_CODE].id,
                amount_minor=1_000,
                settled_on=CASH_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            seed.user.id,
            entity_id=seed.entity.id,
        )
    assert exc.value.error_type == "not_found"
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_a_staged_batch_is_refused_without_a_journal(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed, posted=False)
    item = await _post(
        db,
        batch,
        seed,
        "ap_bill",
        external_id="AP-0001",
        amount_minor=AP_BILL,
        document_reference="BILL-MIG-0001",
    )

    await _assert_refused(
        db, item, seed, error_type="batch_not_posted", amount_minor=10_000
    )


@pytest.mark.asyncio
async def test_a_bank_item_is_refused_without_a_journal(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "bank_withdrawal",
        external_id="BANK-0001",
        amount_minor=BANK_WITHDRAWAL,
    )

    await _assert_refused(
        db, item, seed, error_type="bank_item_not_settleable", amount_minor=1_000
    )


@pytest.mark.asyncio
async def test_an_inactive_bank_account_is_refused(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )

    await _assert_refused(
        db,
        item,
        seed,
        error_type="bank_account_missing",
        amount_minor=1_000,
        bank_account_id=seed.accounts["1210"].id,
    )


@pytest.mark.asyncio
async def test_another_entitys_bank_account_is_refused(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    other = await _seed_other_entity(db, seed.user)

    await _assert_refused(
        db,
        item,
        seed,
        error_type="bank_account_missing",
        amount_minor=1_000,
        bank_account_id=other.accounts[BANK_CODE].id,
    )


@pytest.mark.asyncio
async def test_a_non_bank_account_is_not_a_cash_leg(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )

    await _assert_refused(
        db,
        item,
        seed,
        error_type="bank_account_invalid",
        amount_minor=1_000,
        bank_account_id=seed.accounts["1100"].id,
    )


# ---------------------------------------------------------------------------
# 5. Identity — anonymous and inactive callers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_and_inactive_callers_are_refused(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    item_id = item.id

    await _assert_refused(
        db,
        item,
        seed,
        error_type="authentication_required",
        amount_minor=1_000,
        user_id=None,
    )

    inactive = User(
        id=uuid.uuid4(),
        email=f"inactive-{uuid.uuid4().hex[:10]}@example.com",
        hashed_password="x",
        display_name="Inactive User",
        role="owner",
        is_active=False,
    )
    db.add(inactive)
    db.info["settle_users"].append(inactive.id)
    await db.commit()

    # Reload the item for the second refused attempt: the first attempt
    # ended its read transaction, so a fresh identity-mapped row is safest.
    item = await db.get(OpeningItem, item_id)
    await _assert_refused(
        db,
        item,
        seed,
        error_type="authentication_required",
        amount_minor=1_000,
        user_id=inactive.id,
    )


# ---------------------------------------------------------------------------
# 6. Idempotency — one key, one journal, one decrement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replay_returns_the_same_settlement_and_posts_once(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    key = uuid.uuid4()

    first = await _settle(
        db, item, seed, amount_minor=200_000, idempotency_key=key
    )
    assert first.outstanding_minor == 300_000
    assert first.status == "open"
    assert await _settlement_count(db, item.id) == 1
    assert await _key_journal_count(db, key) == 1

    # Same key, same payload: the recorded settlement comes back untouched.
    replay = await _settle(
        db, item, seed, amount_minor=200_000, idempotency_key=key
    )
    assert replay.id == first.id
    assert replay.transaction_id == first.transaction_id
    assert replay.outstanding_minor == 300_000
    assert replay.status == "open"
    assert await _settlement_count(db, item.id) == 1
    assert await _key_journal_count(db, key) == 1

    # Finish the item with a fresh key, then replay the first one again:
    # the item is settled now, so the replay must still return the stored
    # settlement without decrementing a third time.
    second = await _settle(db, item, seed, amount_minor=300_000)
    assert second.status == "settled"

    after = await _settle(
        db, item, seed, amount_minor=200_000, idempotency_key=key
    )
    assert after.id == first.id
    assert after.outstanding_minor == 0
    assert after.status == "settled"
    assert await _settlement_count(db, item.id) == 2
    assert await _key_journal_count(db, key) == 1


@pytest.mark.asyncio
async def test_the_same_key_with_a_different_payload_is_refused(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    key = uuid.uuid4()

    first = await _settle(
        db, item, seed, amount_minor=100_000, idempotency_key=key
    )
    item_id = item.id
    assert first.outstanding_minor == 400_000
    assert await _settlement_count(db, item_id) == 1
    assert await _key_journal_count(db, key) == 1

    payloads = [
        # Different amount.
        {"amount_minor": 200_000},
        # Different cash date.
        {"amount_minor": 100_000, "settled_on": CASH_DATE + timedelta(days=1)},
        # Different bank account.
        {
            "amount_minor": 100_000,
            "bank_account_id": seed.accounts["1220"].id,
        },
        # Different reference.
        {"amount_minor": 100_000, "reference": "OTHER-REF"},
    ]
    for overrides in payloads:
        with pytest.raises(OpeningItemError) as exc:
            await _settle(
                db,
                item,
                seed,
                idempotency_key=key,
                **overrides,
            )
        assert exc.value.error_type == "idempotency_conflict"
        assert exc.value.status_code == 409

        # The refusal wrote nothing; ending the read transaction keeps the
        # seeded instances loaded (rollback would expire them).
        await db.commit()
        item = await db.get(OpeningItem, item_id)
        assert await _settlement_count(db, item_id) == 1
        assert await _key_journal_count(db, key) == 1
        outstanding = (
            await db.execute(
                select(OpeningItem.outstanding_minor).where(
                    OpeningItem.id == item_id
                )
            )
        ).scalar_one()
        assert outstanding == 400_000


# ---------------------------------------------------------------------------
# 7. The MCP/chat tool path passes the caller's identity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_mcp_tool_settles_and_passes_the_caller(db) -> None:
    from src.services.tool_executor import ToolExecutor

    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    key = uuid.uuid4()
    params = {
        "item_id": str(item.id),
        "bank_account_id": str(seed.accounts[BANK_CODE].id),
        "amount_minor": 200_000,
        "settled_on": CASH_DATE.isoformat(),
        "idempotency_key": str(key),
        "entity_id": str(seed.entity.id),
    }

    envelope = await ToolExecutor.execute(
        db,
        "migration.settle_opening_item",
        params,
        user_id=seed.user.id,
    )
    assert envelope["success"] is True
    result = envelope["result"]
    assert result["opening_item_id"] == str(item.id)
    assert result["transaction_id"]
    assert result["amount_minor"] == 200_000
    assert result["outstanding_minor"] == 300_000
    assert result["status"] == "open"

    settlement = await db.get(
        OpeningItemSettlement, uuid.UUID(result["id"])
    )
    assert settlement.created_by == seed.user.id

    # The same key through the tool returns the same settlement, once.
    replay = await ToolExecutor.execute(
        db,
        "migration.settle_opening_item",
        params,
        user_id=seed.user.id,
    )
    assert replay["success"] is True
    assert replay["result"]["id"] == result["id"]
    assert await _settlement_count(db, item.id) == 1
    assert await _key_journal_count(db, key) == 1

    # The executor refuses an anonymous caller before the handler runs.
    anonymous = await ToolExecutor.execute(
        db,
        "migration.settle_opening_item",
        params,
        user_id=None,
    )
    assert anonymous["success"] is False
    assert anonymous["type"] == "unauthenticated_tool"
    assert await _settlement_count(db, item.id) == 1


# ---------------------------------------------------------------------------
# 8. The REST route — same owner/admin gate and typed error contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_rest_route_settles_and_refuses_a_non_admin(db) -> None:
    import httpx

    from src.config.database import get_db
    from src.index import app
    from src.middleware.auth import get_current_user

    seed = await _seed(db)
    batch = await _batch(db, seed)
    item = await _post(
        db,
        batch,
        seed,
        "ar_invoice",
        external_id="AR-0001",
        amount_minor=AR_INVOICE,
        document_reference="INV-MIG-0001",
    )
    key = uuid.uuid4()
    payload = {
        "bank_account_id": str(seed.accounts[BANK_CODE].id),
        "amount_minor": AR_INVOICE,
        "settled_on": CASH_DATE.isoformat(),
        "idempotency_key": str(key),
        "reference": "REC-HTTP-1",
    }

    async def _override_db():
        yield db

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=seed.user.id, role="owner", is_active=True
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/migration/opening-items/"
                f"{item.id}/settle?entity_id={seed.entity.id}",
                json=payload,
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["opening_item_id"] == str(item.id)
            assert body["status"] == "settled"
            assert body["outstanding_minor"] == 0

            # The route carries commit/rollback's owner/admin gate.
            app.dependency_overrides[get_current_user] = (
                lambda: SimpleNamespace(
                    id=seed.user.id, role="accountant", is_active=True
                )
            )
            forbidden = await client.post(
                "/api/v1/migration/opening-items/"
                f"{item.id}/settle?entity_id={seed.entity.id}",
                json={**payload, "idempotency_key": str(uuid.uuid4())},
            )
            assert forbidden.status_code == 403

            # A typed service refusal reaches HTTP as the migration error
            # contract: the service's status code and message.
            app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
                id=seed.user.id, role="owner", is_active=True
            )
            second = await _post(
                db,
                batch,
                seed,
                "ar_invoice",
                external_id="AR-0002",
                amount_minor=100_000,
                document_reference="INV-MIG-0002",
            )
            refused = await client.post(
                "/api/v1/migration/opening-items/"
                f"{second.id}/settle?entity_id={seed.entity.id}",
                json={
                    **payload,
                    "amount_minor": 100_001,
                    "idempotency_key": str(uuid.uuid4()),
                },
            )
            assert refused.status_code == 422
            assert "exceeds" in refused.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# 9. Migration head — 060 and a clean downgrade/upgrade round-trip
# ---------------------------------------------------------------------------


def _run_alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        env={**os.environ, "DATABASE_URL": URL},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.asyncio
async def test_migration_head_is_060_and_downgrade_upgrade_round_trips(db) -> None:
    version = (
        await db.execute(text("select version_num from alembic_version"))
    ).scalar_one()
    assert version == "060"

    # Release the session's snapshot so the DDL can take its lock.
    await db.rollback()
    await asyncio.to_thread(_run_alembic, "downgrade", "059")
    try:
        gone = (
            await db.execute(
                text(
                    "select to_regclass("
                    "'public.opening_item_settlements')"
                )
            )
        ).scalar_one()
        assert gone is None
    finally:
        await db.rollback()
        await asyncio.to_thread(_run_alembic, "upgrade", "head")

    version = (
        await db.execute(text("select version_num from alembic_version"))
    ).scalar_one()
    assert version == "060"
    back = (
        await db.execute(
            text(
                "select to_regclass("
                "'public.opening_item_settlements')"
            )
        )
    ).scalar_one()
    assert back == "opening_item_settlements"
