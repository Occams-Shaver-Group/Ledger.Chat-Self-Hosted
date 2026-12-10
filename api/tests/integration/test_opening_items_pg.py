"""Contract F-MA-01 — opening items against a REAL Postgres.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database.  The
fixture seeds a fresh entity and deletes only the rows that entity owns, so
the file can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_opening_items_pg.py -q

No mocks: the tests drive ``OpeningItemService`` over the migrated schema and
the real ``TransactionService``.  They prove the six clearing journals, the
absence of Revenue/VAT postings, the stored metadata, and the typed refusals.
"""

from __future__ import annotations

import os
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.migration import (
    AR_AP_KINDS,
    MigrationBatch,
    OpeningItem,
)
from src.models.transaction import Posting, Transaction, VATLine
from src.models.user import User
from src.services.opening_item_service import OpeningItemError, OpeningItemService
from src.services.transaction_service import TransactionService
from src.validators.migration import MigrationBatchCreate, OpeningItemCreate

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

CUTOVER = date(2026, 3, 31)
DUE = date(2026, 4, 30)


# ---------------------------------------------------------------------------
# Fixture — a session on the scratch DB, cleaned after each test
# ---------------------------------------------------------------------------


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    """Delete the rows one seeded entity owns, child tables first."""
    params = {"entity_id": entity_id}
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
        session.info["mode_a_entities"] = []
        session.info["mode_a_users"] = []
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["mode_a_entities"]):
            await _cleanup_entity(session, entity_id)
        for user_id in session.info["mode_a_users"]:
            await session.execute(
                text("delete from users where id = :user_id"),
                {"user_id": user_id},
            )
        await session.commit()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _seed(
    db,
    *,
    user_role: str = "owner",
    with_controls: bool = True,
) -> SimpleNamespace:
    """Seed a fresh user, entity, COA and contact for one test."""
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"mode-a-{suffix}@example.com",
        hashed_password="x",
        display_name="Mode A Owner",
        role=user_role,
        is_active=True,
    )
    db.add(user)
    db.info["mode_a_users"].append(user.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"Mode A {suffix} Ltd",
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
    db.info["mode_a_entities"].append(entity.id)
    await db.flush()

    def account(code: str, name: str, category: str, type_: str) -> Account:
        row = Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code=code,
            name=name,
            category=category,
            type=type_,
            is_active=True,
        )
        db.add(row)
        return row

    clearing = account("3200", "Opening Balance Clearing", "Equity", "Equity")
    accounts = {"3200": clearing}
    if with_controls:
        accounts["1100"] = account(
            "1100", "Trade Debtors", "Asset", "CurrentAsset"
        )
        accounts["2000"] = account(
            "2000", "Trade Creditors", "Liability", "CurrentLiability"
        )
        accounts["1200"] = account(
            "1200", "Bank Current Account", "Asset", "Bank"
        )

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


async def _batch(
    db,
    seed: SimpleNamespace,
    *,
    tax_basis: str | None = "accrual",
    currency: str = "GBP",
) -> MigrationBatch:
    batch = await OpeningItemService.create_batch(
        db,
        MigrationBatchCreate(
            entity_id=seed.entity.id,
            source_platform="sage",
            cutover_date=CUTOVER,
            currency=currency,
            clearing_account_code="3200",
            idempotency_key=uuid.uuid4(),
            tax_basis=tax_basis,
        ),
    )
    await db.commit()
    return batch


def _item(
    seed: SimpleNamespace,
    kind: str,
    *,
    external_id: str | None = None,
    amount_minor: int = 10_000,
    **overrides,
) -> OpeningItemCreate:
    """A valid item of the given kind, with optional field overrides."""
    values = {
        "kind": kind,
        "source_system": "sage",
        "external_id": external_id or f"{kind}-{uuid.uuid4().hex}",
        "issue_date": CUTOVER,
        "currency": "GBP",
        "amount_minor": amount_minor,
    }
    if kind in AR_AP_KINDS:
        values.update(
            contact_id=seed.contact.id,
            document_reference=f"DOC-{uuid.uuid4().hex[:10]}",
            due_date=DUE,
            tax_code="20%",
            tax_amount_minor=0,
        )
    else:
        values.update(bank_account_code="1200")
    values.update(overrides)
    return OpeningItemCreate(**values)


async def _post(
    db,
    batch: MigrationBatch,
    data: OpeningItemCreate,
    seed: SimpleNamespace,
) -> OpeningItem:
    """Post with the seeded owner, exercising the approval gate path."""
    return await OpeningItemService.post_item(
        db, batch, data, user_id=seed.user.id
    )


async def _legs(db, transaction_id: uuid.UUID) -> dict[str, tuple[int, int]]:
    """Return ``{account_code: (debit, credit)}`` for a transaction."""
    rows = (
        await db.execute(
            select(Posting, Account.code)
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == transaction_id)
        )
    ).all()
    return {code: (posting.debit_amount, posting.credit_amount) for posting, code in rows}


async def _posted_transaction(db, item: OpeningItem) -> Transaction:
    transaction = await db.get(Transaction, item.transaction_id)
    assert transaction is not None
    return transaction


# ---------------------------------------------------------------------------
# The six journals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_all_six_kinds_post_the_expected_two_leg_journal(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)

    cases = [
        ("ar_invoice", "1100", "3200", False),
        ("ar_credit", "3200", "1100", False),
        ("ap_bill", "3200", "2000", False),
        ("ap_credit", "2000", "3200", False),
        ("bank_withdrawal", "3200", "1200", True),
        ("bank_deposit", "1200", "3200", True),
    ]

    for kind, debit_code, credit_code, is_bank in cases:
        item = await _post(db, batch, _item(seed, kind), seed)
        transaction = await _posted_transaction(db, item)

        assert transaction.status == "posted"
        assert transaction.currency == "GBP"
        assert transaction.effective_date == CUTOVER
        assert transaction.migration_batch_id == batch.id
        if is_bank:
            assert transaction.contact_id is None

        legs = await _legs(db, transaction.id)
        assert len(legs) == 2
        assert sum(debit for debit, _ in legs.values()) == 10_000
        assert sum(credit for _, credit in legs.values()) == 10_000
        assert legs[debit_code] == (10_000, 0)
        assert legs[credit_code] == (0, 10_000)

        # No VAT line and no Revenue/Expense account posting.
        vat_count = await db.scalar(
            select(func.count())
            .select_from(VATLine)
            .join(Posting, Posting.id == VATLine.posting_id)
            .where(Posting.transaction_id == transaction.id)
        )
        assert vat_count == 0
        nature = (
            await db.execute(
                select(Account.category)
                .join(Posting, Posting.account_id == Account.id)
                .where(
                    Posting.transaction_id == transaction.id,
                    Account.category.in_(("Revenue", "Expense")),
                )
            )
        ).scalars().all()
        assert nature == []

        # The item records the journal and starts fully outstanding.
        assert item.transaction_id == transaction.id
        assert item.batch_id == batch.id
        assert item.entity_id == seed.entity.id
        assert item.status == "open"
        assert item.amount_minor == 10_000
        assert item.base_amount_minor == 10_000
        assert item.outstanding_minor == item.base_amount_minor
        assert item.currency == "GBP"
        assert item.exchange_rate_e8 is None
        assert item.issue_date == CUTOVER

        if is_bank:
            assert item.bank_account_id == seed.accounts["1200"].id
            assert item.due_date is None
            assert item.tax_code is None
        else:
            assert item.contact_id == seed.contact.id
            assert item.document_reference is not None
            assert item.due_date == DUE
            assert item.tax_code == "20%"
            assert item.tax_amount_minor == 0
            assert item.tax_basis == "accrual"


@pytest.mark.asyncio
async def test_foreign_currency_translates_to_base_and_stores_the_rate(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)

    item = await _post(
        db,
        batch,
        _item(
            seed,
            "ar_invoice",
            currency="EUR",
            exchange_rate="0.85",
            amount_minor=10_000,
        ),
        seed,
    )

    assert item.currency == "EUR"
    assert item.amount_minor == 10_000
    assert item.base_amount_minor == 8_500
    assert item.outstanding_minor == 8_500
    assert item.exchange_rate_e8 == 85_000_000

    transaction = await _posted_transaction(db, item)
    # The journal itself is base currency and carries no document rate.
    assert transaction.currency == "GBP"
    assert transaction.exchange_rate_e8 is None
    assert transaction.total_amount == 8_500

    legs = await _legs(db, transaction.id)
    assert legs["1100"] == (8_500, 0)
    assert legs["3200"] == (0, 8_500)


# ---------------------------------------------------------------------------
# Refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ar_and_ap_refuse_incomplete_metadata(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)

    # The Pydantic schema refuses the same gaps before the service is reached.
    with pytest.raises(ValidationError):
        _item(seed, "ar_invoice", contact_id=None)

    cases = [
        ("contact_id", None, "contact_required"),
        ("document_reference", None, "document_reference_required"),
        ("due_date", None, "due_date_required"),
        ("tax_code", None, "tax_code_required"),
        ("tax_amount_minor", None, "tax_amount_required"),
    ]
    for kind in ("ar_invoice", "ap_bill"):
        for field, value, error_type in cases:
            data = _item(seed, kind)
            setattr(data, field, value)
            with pytest.raises(OpeningItemError) as raised:
                await _post(db, batch, data, seed)
            assert raised.value.error_type == error_type, (kind, field)


@pytest.mark.asyncio
async def test_tax_basis_must_be_given_or_inherited(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed, tax_basis=None)

    data = _item(seed, "ap_bill", tax_basis=None)
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, data, seed)
    assert raised.value.error_type == "tax_basis_required"


@pytest.mark.asyncio
async def test_bank_kinds_require_a_bank_account_code(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)

    data = _item(seed, "bank_withdrawal")
    data.bank_account_code = None
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, data, seed)
    assert raised.value.error_type == "bank_account_required"


@pytest.mark.asyncio
async def test_missing_inactive_and_wrong_category_accounts_are_refused(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)

    # Missing bank account code.
    with pytest.raises(OpeningItemError) as raised:
        await _post(
            db,
            batch,
            _item(seed, "bank_deposit", bank_account_code="9999"),
            seed,
        )
    assert raised.value.error_type == "account_missing"

    # Inactive bank account.
    bank = seed.accounts["1200"]
    bank.is_active = False
    await db.flush()
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, _item(seed, "bank_deposit"), seed)
    assert raised.value.error_type == "account_missing"
    bank.is_active = True
    await db.flush()

    # Clearing account that is not Equity.
    clearing = seed.accounts["3200"]
    clearing.category = "Liability"
    await db.flush()
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, _item(seed, "ar_invoice"), seed)
    assert raised.value.error_type == "account_invalid"
    clearing.category = "Equity"
    await db.flush()

    # AR control that is not an Asset.
    ar = seed.accounts["1100"]
    ar.category = "Liability"
    await db.flush()
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, _item(seed, "ar_invoice"), seed)
    assert raised.value.error_type == "account_invalid"
    ar.category = "Asset"
    await db.flush()

    # AP control that is not a Liability.
    ap = seed.accounts["2000"]
    ap.category = "Asset"
    await db.flush()
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, _item(seed, "ap_bill"), seed)
    assert raised.value.error_type == "account_invalid"
    ap.category = "Liability"
    await db.flush()

    # The same valid item now posts: the refusals did not poison the batch.
    item = await _post(db, batch, _item(seed, "ar_invoice"), seed)
    assert item.transaction_id is not None


@pytest.mark.asyncio
async def test_another_entitys_control_accounts_are_not_visible(db) -> None:
    complete = await _seed(db)
    clearing_only = await _seed(db, with_controls=False)
    batch = await _batch(db, clearing_only)

    # The code exists for the other entity, but resolution is entity-scoped.
    assert complete.accounts["1100"].code == "1100"
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, _item(clearing_only, "ar_invoice"), clearing_only)
    assert raised.value.error_type == "account_missing"


@pytest.mark.asyncio
async def test_duplicate_external_id_is_refused_but_an_exact_retry_returns_it(
    db,
) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    data = _item(seed, "ar_invoice", external_id="EXT-DUPLICATE-1")

    first = await _post(db, batch, data, seed)
    retry = await _post(db, batch, data, seed)
    assert retry.id == first.id

    other_batch = await _batch(db, seed)
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, other_batch, data, seed)
    assert raised.value.error_type == "duplicate"


@pytest.mark.asyncio
async def test_voided_item_allows_the_same_source_keys_but_an_open_duplicate_does_not(
    db,
) -> None:
    """Contract F-MA-05: a void row frees its source key; an open row does not.

    A rollback voids the batch's items, so re-committing the same source
    document must be able to insert a fresh item. While that fresh item is
    open, the key is taken again and a second attempt is a typed duplicate.
    """
    seed = await _seed(db)
    batch = await _batch(db, seed)
    data = _item(seed, "ar_invoice", external_id="EXT-VOID-REUSE-1")

    first = await _post(db, batch, data, seed)
    assert first.status == "open"

    # Reverse the original journal and void its item exactly as a rollback
    # does, then try the same source keys again.
    await TransactionService.reverse_transaction(
        db,
        first.transaction_id,
        entity_id=seed.entity.id,
        mirror=False,
        allow_batch_owned=True,
    )
    first.status = "void"
    await db.commit()

    reusing_batch = await _batch(db, seed)
    reused = await _post(db, reusing_batch, data, seed)

    assert reused.id != first.id
    assert reused.status == "open"
    assert reused.batch_id == reusing_batch.id
    assert reused.entity_id == seed.entity.id
    assert reused.source_system == first.source_system == "sage"
    assert reused.external_id == first.external_id
    assert reused.transaction_id is not None
    assert reused.transaction_id != first.transaction_id

    # The new item is open, so the source key is live again: another attempt
    # (even from another batch) is refused as a duplicate.
    second_reuse_batch = await _batch(db, seed)
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, second_reuse_batch, data, seed)
    assert raised.value.error_type == "duplicate"


@pytest.mark.asyncio
async def test_duplicate_batch_idempotency_key_is_refused(db) -> None:
    seed = await _seed(db)
    key = uuid.uuid4()
    data = MigrationBatchCreate(
        entity_id=seed.entity.id,
        source_platform="sage",
        cutover_date=CUTOVER,
        currency="GBP",
        clearing_account_code="3200",
        idempotency_key=key,
    )

    await OpeningItemService.create_batch(db, data)
    await db.commit()

    with pytest.raises(OpeningItemError) as raised:
        await OpeningItemService.create_batch(db, data)
    assert raised.value.error_type == "duplicate"


@pytest.mark.asyncio
async def test_an_item_asserting_another_entity_is_refused(db) -> None:
    seed = await _seed(db)
    other = await _seed(db)
    batch = await _batch(db, seed)

    data = _item(seed, "ar_invoice")
    data.entity_id = other.entity.id
    with pytest.raises(OpeningItemError) as raised:
        await _post(db, batch, data, seed)
    assert raised.value.error_type == "entity_mismatch"


@pytest.mark.asyncio
async def test_approval_gate_leaves_the_draft_and_names_it(db) -> None:
    seed = await _seed(db, user_role="viewer")
    batch = await _batch(db, seed)

    with pytest.raises(OpeningItemError) as raised:
        await _post(
            db,
            batch,
            _item(seed, "ar_invoice", amount_minor=60_000),
            seed,
        )

    assert raised.value.error_type == "approval_required"
    assert raised.value.transaction_id is not None

    transaction = await db.get(Transaction, raised.value.transaction_id)
    assert transaction is not None
    await db.refresh(transaction)
    assert transaction.status == "draft"

    item_count = await db.scalar(
        select(func.count())
        .select_from(OpeningItem)
        .where(OpeningItem.transaction_id == transaction.id)
    )
    assert item_count == 0
