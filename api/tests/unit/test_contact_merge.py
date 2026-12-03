"""Contract F51 — merge duplicate contacts.

The service half runs on a REAL async ORM (in-memory SQLite, the
``test_account_drilldown`` DDL pattern): the contract is about rows — every
contact reference must move, none may keep pointing at the archived source,
and the F37 drill-down must resolve the moved transactions to the target's
name.  The route half mocks the service (the existing contact-route
pattern) and asserts the HTTP contract and the owner/admin gate.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.index import app
from src.models.account import Account
from src.models.bank_account import BankTransaction
from src.models.contact import Contact
from src.models.invoice import CreditNote, Invoice
from src.models.recurring import RecurringInvoice, RecurringTransaction
from src.models.transaction import Transaction
from src.services.contact_service import (
    ContactMergeError,
    ContactNotFoundError,
    ContactService,
    same_type_family,
)
from src.services.transaction_service import TransactionService

# ---------------------------------------------------------------------------
# SQLite schema — every table the merge touches, plus the drill-down's
# accounts/postings.  Only the columns the ORM reads or the UPDATE writes.
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id CHAR(36) PRIMARY KEY NOT NULL,
        code VARCHAR(10) NOT NULL UNIQUE,
        name VARCHAR(255) NOT NULL,
        category VARCHAR(20) NOT NULL,
        type VARCHAR(30) NOT NULL,
        parent_id CHAR(36),
        entity_id CHAR(36),
        vat_rate VARCHAR(10),
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        reference VARCHAR(14) UNIQUE,
        description TEXT,
        contact_id CHAR(36),
        entity_id CHAR(36),
        document_reference VARCHAR(64),
        counterparty_required BOOLEAN NOT NULL DEFAULT 0,
        total_amount INTEGER,
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        exchange_rate_e8 BIGINT,
        base_currency VARCHAR(3),
        mirror_hub_account_code VARCHAR(10),
        status VARCHAR(10) NOT NULL DEFAULT 'draft',
        effective_date DATE,
        idempotency_key CHAR(36) UNIQUE,
        recorded_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS postings (
        created_by CHAR(36),
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        transaction_id CHAR(36) NOT NULL,
        account_id CHAR(36) NOT NULL,
        debit_amount INTEGER NOT NULL DEFAULT 0,
        credit_amount INTEGER NOT NULL DEFAULT 0,
        description TEXT,
        asset VARCHAR(20),
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vat_lines (
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        posting_id CHAR(36) NOT NULL,
        vat_rate VARCHAR(10) NOT NULL,
        vat_amount INTEGER NOT NULL,
        net_amount INTEGER NOT NULL,
        vat_type VARCHAR(6) NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contacts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        type VARCHAR(10) NOT NULL,
        name VARCHAR(255) NOT NULL,
        company VARCHAR(255),
        email VARCHAR(255),
        phone VARCHAR(50),
        address_line1 VARCHAR(255),
        address_line2 VARCHAR(255),
        city VARCHAR(100),
        postcode VARCHAR(10),
        country VARCHAR(2) NOT NULL DEFAULT 'GB',
        vat_number VARCHAR(20),
        payment_terms VARCHAR(50) NOT NULL DEFAULT 'Net 30',
        default_gl_account_id CHAR(36),
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        status VARCHAR(10) NOT NULL DEFAULT 'active',
        total_invoiced INTEGER NOT NULL DEFAULT 0,
        total_paid INTEGER NOT NULL DEFAULT 0,
        total_owing INTEGER NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # The real schema has both (migration 003).  Without them here, a merge
    # that takes the identity before the retired row releases it passes in
    # SQLite and 500s on Postgres.
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_contacts_email_unique ON contacts (email)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_contacts_vat_unique "
    "ON contacts (vat_number)",
    """
    CREATE TABLE IF NOT EXISTS invoices (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        contact_id CHAR(36) NOT NULL,
        transaction_id CHAR(36),
        entity_id CHAR(36),
        updated_at DATETIME,
        buyer_reference VARCHAR(100),
        payment_means_code VARCHAR(3),
        vat_exemption_reason VARCHAR(500)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invoice_settlements (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36) NOT NULL
            REFERENCES invoices(id) ON DELETE CASCADE,
        transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        amount_document INTEGER NOT NULL,
        amount_base INTEGER NOT NULL,
        ar_base INTEGER NOT NULL,
        fx_difference INTEGER NOT NULL,
        settled_on DATE NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS credit_notes (
        created_by CHAR(36),
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        contact_id CHAR(36) NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_transactions (
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        contact_id CHAR(36)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recurring_transactions (
        id CHAR(36) PRIMARY KEY NOT NULL,
        contact_id CHAR(36)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS recurring_invoices (
        id CHAR(36) PRIMARY KEY NOT NULL,
        contact_id CHAR(36) NOT NULL
    )
    """,
]

#: table → (model, number of rows inserted against the SOURCE) — after the
#: merge every one of these must point at the TARGET instead.
_MOVED_TABLES = [
    ("transactions", Transaction, 3),
    ("invoices", Invoice, 1),
    ("credit_notes", CreditNote, 1),
    ("bank_transactions", BankTransaction, 1),
    ("recurring_transactions", RecurringTransaction, 1),
    ("recurring_invoices", RecurringInvoice, 1),
]


def _contact(
    *,
    name: str,
    type: str = "supplier",
    status: str = "active",
    total_invoiced: int = 0,
    total_paid: int = 0,
    total_owing: int = 0,
    now: datetime,
) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        type=type,
        name=name,
        company=None,
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="GB",
        vat_number=None,
        payment_terms="Net 30",
        default_gl_account_id=None,
        currency="GBP",
        status=status,
        total_invoiced=total_invoiced,
        total_paid=total_paid,
        total_owing=total_owing,
        created_at=now,
        updated_at=now,
    )


async def _insert_ledger_row(
    db: AsyncSession, *, contact_id: uuid.UUID, account_id: uuid.UUID, reference: str
) -> None:
    """One posted transaction with a posting to the account (F37 reads it)."""
    tx_id = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO transactions "
            "(id, reference, description, contact_id, status, effective_date, "
            " total_amount, currency) "
            "VALUES (:id, :ref, :desc, :cid, 'posted', :day, 0, 'GBP')"
        ),
        {
            "id": tx_id.hex,
            "ref": reference,
            "desc": f"Test {reference}",
            "cid": contact_id.hex,
            "day": date(2026, 6, 1),
        },
    )
    await db.execute(
        text(
            "INSERT INTO postings "
            "(id, transaction_id, account_id, debit_amount, credit_amount) "
            "VALUES (:id, :tid, :aid, 10000, 0)"
        ),
        {
            "id": uuid.uuid4().hex,
            "tid": tx_id.hex,
            "aid": account_id.hex,
        },
    )


async def _make_world(
    *,
    target_type: str = "supplier",
    source_type: str = "supplier",
    target_status: str = "active",
    source_status: str = "active",
    source_rows: bool = True,
) -> SimpleNamespace:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    db = factory()
    now = datetime(2026, 6, 27, 12, 0, tzinfo=UTC)

    account = Account(
        id=uuid.uuid4(),
        code="1100",
        name="Trade Debtors",
        category="Asset",
        type="CurrentAsset",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    target = _contact(
        name="Target Supplier",
        type=target_type,
        status=target_status,
        total_invoiced=1500,
        total_paid=900,
        total_owing=600,
        now=now,
    )
    source = _contact(
        name="Source Supplier",
        type=source_type,
        status=source_status,
        total_invoiced=500,
        total_paid=200,
        total_owing=300,
        now=now,
    )
    db.add_all([account, target, source])
    await db.flush()

    if source_rows:
        await _insert_ledger_row(
            db, contact_id=source.id, account_id=account.id, reference="JE-2026-0001"
        )
        await _insert_ledger_row(
            db, contact_id=source.id, account_id=account.id, reference="JE-2026-0002"
        )
        # A third transaction already on the TARGET — the merge must leave
        # it alone and the source count must not include it.
        await _insert_ledger_row(
            db, contact_id=target.id, account_id=account.id, reference="JE-2026-0003"
        )
        for table, _model, _count in _MOVED_TABLES[1:]:
            await db.execute(
                text(f"INSERT INTO {table} (id, contact_id) VALUES (:id, :cid)"),
                {"id": uuid.uuid4().hex, "cid": source.id.hex},
            )

    await db.commit()
    return SimpleNamespace(
        db=db,
        engine=engine,
        factory=factory,
        account=account,
        target=target,
        source=source,
    )


@pytest.fixture
async def merge_world_factory() -> SimpleNamespace:
    """Build worlds on demand; close every session/engine afterwards."""
    worlds: list[SimpleNamespace] = []

    async def make(**kwargs: Any) -> SimpleNamespace:
        world = await _make_world(**kwargs)
        worlds.append(world)
        return world

    yield make

    for world in worlds:
        await world.db.close()
        await world.engine.dispose()


async def _count(check: AsyncSession, model: Any, contact_id: uuid.UUID) -> int:
    return (
        await check.execute(
            select(func.count()).select_from(model).where(model.contact_id == contact_id)
        )
    ).scalar_one()


# ---------------------------------------------------------------------------
# Type family — the pure rule
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("left", "right", "allowed"),
    [
        ("supplier", "supplier", True),
        ("customer", "customer", True),
        ("other", "other", True),
        ("supplier", "both", True),   # both counts as either role (F50)
        ("both", "supplier", True),
        ("customer", "both", True),
        ("both", "customer", True),
        ("both", "both", True),
        ("supplier", "customer", False),
        ("other", "both", False),
        ("other", "supplier", False),
    ],
)
def test_type_family_rule(left: str, right: str, allowed: bool) -> None:
    assert same_type_family(left, right) is allowed


# ---------------------------------------------------------------------------
# Service — the merge itself
# ---------------------------------------------------------------------------

async def test_merge_moves_every_row_sums_balances_and_archives_source(
    merge_world_factory: SimpleNamespace,
) -> None:
    world = await merge_world_factory()
    target, source = world.target, world.source

    result = await ContactService.merge(world.db, target.id, source.id, uuid.uuid4())

    assert result["source_archived"] is True
    assert result["target"].id == target.id
    assert result["moved"] == {
        "transactions": 2,
        "invoices": 1,
        "credit_notes": 1,
        "bank_transactions": 1,
        "recurring_transactions": 1,
        "recurring_invoices": 1,
    }
    # Summed into the target: (1500, 900, 600) + (500, 200, 300).
    assert result["target"].total_invoiced == 2000
    assert result["target"].total_paid == 1100
    assert result["target"].total_owing == 900

    # Persisted, and no row anywhere still points at the source.
    async with world.factory() as check:
        fresh_target = await check.get(Contact, target.id)
        fresh_source = await check.get(Contact, source.id)
        assert fresh_source.status == "archived"
        assert (
            fresh_target.total_invoiced,
            fresh_target.total_paid,
            fresh_target.total_owing,
        ) == (2000, 1100, 900)
        for table, model, expected in _MOVED_TABLES:
            assert await _count(check, model, source.id) == 0, table
            assert await _count(check, model, target.id) == expected, table


async def test_merge_repoints_drilldown_to_target_name(
    merge_world_factory: SimpleNamespace,
) -> None:
    """F37 drill-down resolves the moved transaction to the target's name."""
    world = await merge_world_factory()
    target, source = world.target, world.source

    before = await TransactionService.list_for_account(world.db, "1100")
    assert before is not None
    assert {row["contact_name"] for row in before["items"]} == {
        "Source Supplier",
        "Target Supplier",
    }

    await ContactService.merge(world.db, target.id, source.id, uuid.uuid4())

    # A fresh session, as a separate request would use.
    async with world.factory() as check:
        after = await TransactionService.list_for_account(check, "1100")
    assert after is not None
    assert after["count"] == 3
    assert {row["contact_name"] for row in after["items"]} == {"Target Supplier"}


async def test_self_merge_is_refused(
    merge_world_factory: SimpleNamespace,
) -> None:
    world = await merge_world_factory(source_rows=False)

    with pytest.raises(ContactMergeError) as excinfo:
        await ContactService.merge(world.db, world.target.id, world.target.id, None)

    assert excinfo.value.status_code == 422
    assert "itself" in excinfo.value.message


async def test_cross_type_merge_is_refused_and_changes_nothing(
    merge_world_factory: SimpleNamespace,
) -> None:
    world = await merge_world_factory(target_type="supplier", source_type="customer")

    with pytest.raises(ContactMergeError) as excinfo:
        await ContactService.merge(world.db, world.target.id, world.source.id, None)

    assert excinfo.value.status_code == 422
    assert "different type families" in excinfo.value.message

    async with world.factory() as check:
        fresh_source = await check.get(Contact, world.source.id)
        fresh_target = await check.get(Contact, world.target.id)
        assert fresh_source.status == "active"
        assert fresh_target.total_invoiced == 1500
        # The transaction rows still belong to the source.
        assert (
            await check.execute(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.contact_id == world.source.id)
            )
        ).scalar_one() == 2


async def test_merge_commits_exactly_once(
    merge_world_factory: SimpleNamespace,
) -> None:
    """One transaction: exactly one commit, after every step (F51)."""
    world = await merge_world_factory()
    real_commit = world.db.commit
    commits: list[int] = []

    async def commit_spy() -> None:
        commits.append(1)
        await real_commit()

    world.db.commit = commit_spy  # type: ignore[method-assign]
    await ContactService.merge(world.db, world.target.id, world.source.id, uuid.uuid4())
    assert len(commits) == 1


async def test_refused_merge_never_commits(
    merge_world_factory: SimpleNamespace,
) -> None:
    """A validation refusal leaves the transaction untouched (no commit)."""
    world = await merge_world_factory(source_status="archived", source_rows=False)
    commit = AsyncMock()
    world.db.commit = commit  # type: ignore[method-assign]

    with pytest.raises(ContactMergeError):
        await ContactService.merge(
            world.db, world.target.id, world.source.id, uuid.uuid4()
        )

    commit.assert_not_awaited()


@pytest.mark.parametrize(
    ("target_type", "source_type"),
    [("both", "supplier"), ("supplier", "both")],
)
async def test_both_may_merge_with_a_supplier(
    merge_world_factory: SimpleNamespace, target_type: str, source_type: str
) -> None:
    world = await merge_world_factory(
        target_type=target_type, source_type=source_type, source_rows=False
    )

    result = await ContactService.merge(
        world.db, world.target.id, world.source.id, uuid.uuid4()
    )

    assert result["source_archived"] is True
    async with world.factory() as check:
        assert (await check.get(Contact, world.source.id)).status == "archived"


async def test_archived_source_is_refused(
    merge_world_factory: SimpleNamespace,
) -> None:
    world = await merge_world_factory(source_status="archived", source_rows=False)

    with pytest.raises(ContactMergeError) as excinfo:
        await ContactService.merge(world.db, world.target.id, world.source.id, None)

    assert excinfo.value.status_code == 422
    assert "already archived" in excinfo.value.message


async def test_archived_target_is_refused(
    merge_world_factory: SimpleNamespace,
) -> None:
    world = await merge_world_factory(target_status="archived", source_rows=False)

    with pytest.raises(ContactMergeError) as excinfo:
        await ContactService.merge(world.db, world.target.id, world.source.id, None)

    assert excinfo.value.status_code == 422
    assert "archived" in excinfo.value.message


@pytest.mark.parametrize("which", ["target", "source"])
async def test_unknown_id_is_404(
    merge_world_factory: SimpleNamespace, which: str
) -> None:
    world = await merge_world_factory(source_rows=False)
    unknown = uuid.uuid4()
    target_id = unknown if which == "target" else world.target.id
    source_id = unknown if which == "source" else world.source.id

    with pytest.raises(ContactNotFoundError) as excinfo:
        await ContactService.merge(world.db, target_id, source_id, None)

    assert excinfo.value.status_code == 404


# ---------------------------------------------------------------------------
# Route — POST /api/v1/contacts/{contact_id}/merge
# ---------------------------------------------------------------------------

NOW = "2026-06-27T12:00:00Z"

SAMPLE_CONTACT: dict = {
    "id": str(uuid.uuid4()),
    "type": "supplier",
    "name": "Target Supplier",
    "company": None,
    "email": None,
    "phone": None,
    "address_line1": None,
    "address_line2": None,
    "city": None,
    "postcode": None,
    "country": "GB",
    "vat_number": None,
    "payment_terms": "Net 30",
    "default_gl_account_id": None,
    "currency": "GBP",
    "status": "active",
    "total_invoiced": 2000,
    "total_paid": 1100,
    "total_owing": 900,
    "created_at": NOW,
    "updated_at": NOW,
}


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def test_merge_route_returns_target_archived_and_moved(client: TestClient) -> None:
    target_id = uuid.UUID(SAMPLE_CONTACT["id"])
    source_id = uuid.uuid4()
    service_result = {
        "target": dict(SAMPLE_CONTACT),
        "source_archived": True,
        "moved": {"transactions": 2, "invoices": 1},
    }

    with patch(
        "src.routes.contacts.ContactService.merge",
        new_callable=AsyncMock,
    ) as mock_merge:
        mock_merge.return_value = service_result
        response = client.post(
            f"/api/v1/contacts/{target_id}/merge",
            json={"source_id": str(source_id)},
        )

    assert response.status_code == 200
    body = response.json()
    assert body["target"]["id"] == str(target_id)
    assert body["target"]["total_owing"] == 900
    assert body["source_archived"] is True
    assert body["moved"] == {"transactions": 2, "invoices": 1}

    call = mock_merge.await_args
    assert call.args[1] == target_id
    assert call.args[2] == source_id
    assert isinstance(call.args[3], uuid.UUID)  # the caller, from the token


def test_merge_route_404_for_unknown_contact(client: TestClient) -> None:
    with patch(
        "src.routes.contacts.ContactService.merge",
        new_callable=AsyncMock,
    ) as mock_merge:
        mock_merge.side_effect = ContactNotFoundError(str(uuid.uuid4()))
        response = client.post(
            f"/api/v1/contacts/{uuid.uuid4()}/merge",
            json={"source_id": str(uuid.uuid4())},
        )

    assert response.status_code == 404
    assert "not found" in response.json()["detail"]


def test_merge_route_422_carries_a_readable_message(client: TestClient) -> None:
    with patch(
        "src.routes.contacts.ContactService.merge",
        new_callable=AsyncMock,
    ) as mock_merge:
        mock_merge.side_effect = ContactMergeError(
            "cannot merge a customer contact into a supplier contact: "
            "they are different type families"
        )
        response = client.post(
            f"/api/v1/contacts/{uuid.uuid4()}/merge",
            json={"source_id": str(uuid.uuid4())},
        )

    assert response.status_code == 422
    assert "different type families" in response.json()["detail"]


def test_merge_route_requires_owner_or_admin(client: TestClient) -> None:
    from src.middleware.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(),
        email="viewer@example.com",
        role="viewer",
        is_active=True,
    )
    try:
        response = client.post(
            f"/api/v1/contacts/{uuid.uuid4()}/merge",
            json={"source_id": str(uuid.uuid4())},
        )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 403


def test_merge_route_requires_source_id(client: TestClient) -> None:
    response = client.post(f"/api/v1/contacts/{uuid.uuid4()}/merge", json={})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# The merge must HOLD: the retired card can never absorb the next capture
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_survivor_takes_the_unique_identity(
    merge_world_factory: Any,
) -> None:
    """email and VAT number are UNIQUE across all cards, archived included.

    Leaving them on the retired row would both hide them from the survivor
    and block any capture that still carries them, so they move with the
    history.
    """
    world = await merge_world_factory()
    world.source.email = "accounts@source.example"
    world.source.vat_number = "GB123456789"
    await world.db.commit()

    result = await ContactService.merge(
        world.db, world.target.id, world.source.id, uuid.uuid4()
    )

    target = await world.db.get(Contact, world.target.id)
    source = await world.db.get(Contact, world.source.id)
    assert target.email == "accounts@source.example"
    assert target.vat_number == "GB123456789"
    assert source.email is None
    assert source.vat_number is None
    assert result["carried"] == ["email", "vat_number"]


@pytest.mark.asyncio
async def test_a_kept_identity_is_not_overwritten_by_the_merge(
    merge_world_factory: Any,
) -> None:
    """The survivor's own email wins; the retired copy is released."""
    world = await merge_world_factory()
    world.target.email = "pay@target.example"
    world.source.email = "accounts@source.example"
    await world.db.commit()

    result = await ContactService.merge(
        world.db, world.target.id, world.source.id, uuid.uuid4()
    )

    target = await world.db.get(Contact, world.target.id)
    source = await world.db.get(Contact, world.source.id)
    assert target.email == "pay@target.example"
    assert source.email is None
    assert result["carried"] == []


@pytest.mark.asyncio
async def test_a_capture_after_the_merge_cannot_land_on_the_retired_card(
    merge_world_factory: Any,
) -> None:
    """Otherwise the merge would not hold: bills would file against a ghost.

    The retired card stays hidden from the contacts list, so anything
    attached to it disappears from view and cannot be repaired through the
    API (a merge refuses an archived source).
    """
    world = await merge_world_factory()
    world.source.email = "accounts@source.example"
    await world.db.commit()
    await ContactService.merge(
        world.db, world.target.id, world.source.id, uuid.uuid4()
    )

    # By the retired card's own name: a card the human can SEE, never the ghost.
    found, created = await ContactService.find_or_create(world.db, "Source Supplier")
    assert found.id != world.source.id
    assert created is True

    # By the identity it used to carry: the survivor answers, because the
    # merge moved the email.
    found, created = await ContactService.find_or_create(
        world.db, "Some Other Name", email="accounts@source.example"
    )
    assert created is False
    assert found.id == world.target.id

    archived = await world.db.get(Contact, world.source.id)
    assert archived.status == "archived"


@pytest.mark.parametrize("survivor_created_first", [True, False])
@pytest.mark.asyncio
async def test_the_identity_moves_whichever_card_was_created_first(
    merge_world_factory: Any, survivor_created_first: bool
) -> None:
    """SQLAlchemy emits the two UPDATEs in primary-key order.

    Half of all pairs therefore write the survivor before the retired card
    releases the value — which violates the UNIQUE index on Postgres.  Both
    orders must work, so both are forced here.
    """
    world = await merge_world_factory(source_rows=False)
    low, high = uuid.UUID(int=1), uuid.UUID(int=2)
    survivor_pk = low if survivor_created_first else high
    retired_pk = high if survivor_created_first else low
    world.target.id = survivor_pk
    world.source.id = retired_pk
    world.source.email = "accounts@source.example"
    world.source.vat_number = "GB123456789"
    await world.db.commit()

    result = await ContactService.merge(
        world.db, survivor_pk, retired_pk, uuid.uuid4()
    )

    survivor = await world.db.get(Contact, survivor_pk)
    retired = await world.db.get(Contact, retired_pk)
    assert survivor.email == "accounts@source.example"
    assert survivor.vat_number == "GB123456789"
    assert retired.email is None
    assert retired.vat_number is None
    assert retired.status == "archived"
    assert result["carried"] == ["email", "vat_number"]
