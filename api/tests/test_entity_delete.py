"""Issue #9 — an unused company can be deleted, a used one cannot.

The reporter could create a company but had no way to remove one created by
mistake.  The rule they asked for is the one enforced here: deletion is
allowed only while the company has no transactions.  Deletion is the existing
soft-delete flag (``entities.is_active``), exactly like accounts and users, so
the audit trail is never rewritten.

This file starts with the route-level contract; the service-level guard is
exercised against a real in-memory SQLite session further down.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from src.index import app
from src.models.entity import Entity
from src.models.transaction import Transaction
from src.models.user import User
from src.services.entity_service import (
    EntityInUseError,
    EntityNotFoundError,
    EntityService,
)
from src.validators.entity import EntityCreate, EntityUpdate

ENTITY_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)


def make_entity(**overrides) -> Entity:
    defaults = {
        "id": ENTITY_ID,
        "name": "Mistake Holdings Ltd",
        "legal_type": "limited_company",
        "framework": "uk-gaap",
        "fiscal_year_start": "04-06",
        "vat_registered": False,
        "vat_number": None,
        "vat_scheme": None,
        "currency": "GBP",
        "jurisdiction": "GB",
        "tax_system": "vat",
        "accounting_basis": "accrual",
        "ledger_name": "entity-mistake",
        "created_by": USER_ID,
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(overrides)
    return Entity(**defaults)


def make_user(role: str) -> User:
    return User(
        id=USER_ID,
        email="owner@acme.test",
        hashed_password="h",
        display_name="Owner",
        role=role,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_overrides() -> None:
    yield
    app.dependency_overrides.clear()


def _override_auth(user: User) -> None:
    from src.middleware.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: user


# ---------------------------------------------------------------------------
# Route contract
# ---------------------------------------------------------------------------


def test_delete_entity_route_deletes_an_unused_company(client: TestClient) -> None:
    """The reported defect: DELETE /api/v1/entities/{id} did not exist (405).

    An owner deletes a freshly created company; the response is the entity
    with is_active=False, matching the account/user soft-delete shape.
    """
    _override_auth(make_user("owner"))

    with patch(
        "src.routes.entities.EntityService.delete_entity",
        new_callable=AsyncMock,
    ) as mock_delete:
        mock_delete.return_value = make_entity(is_active=False)
        resp = client.delete(f"/api/v1/entities/{ENTITY_ID}")

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == str(ENTITY_ID)
    assert body["is_active"] is False
    mock_delete.assert_awaited_once()
    assert mock_delete.await_args.args[1] == ENTITY_ID


def test_delete_entity_requires_owner_or_admin(client: TestClient) -> None:
    """A viewer cannot delete a company (role guard, 403)."""
    _override_auth(make_user("viewer"))

    resp = client.delete(f"/api/v1/entities/{ENTITY_ID}")

    assert resp.status_code == 403


def test_delete_entity_with_transactions_is_409(client: TestClient) -> None:
    """The requested rule: a company with transactions cannot be deleted."""
    from src.services.entity_service import EntityInUseError

    _override_auth(make_user("owner"))

    with patch(
        "src.routes.entities.EntityService.delete_entity",
        new_callable=AsyncMock,
    ) as mock_delete:
        mock_delete.side_effect = EntityInUseError("Mistake Holdings Ltd")
        resp = client.delete(f"/api/v1/entities/{ENTITY_ID}")

    assert resp.status_code == 409
    body = resp.json()
    assert "cannot be deleted" in body["detail"]
    assert "transactions" in body["detail"]


def test_delete_unknown_entity_is_404(client: TestClient) -> None:
    from src.services.entity_service import EntityNotFoundError

    _override_auth(make_user("owner"))

    with patch(
        "src.routes.entities.EntityService.delete_entity",
        new_callable=AsyncMock,
    ) as mock_delete:
        mock_delete.side_effect = EntityNotFoundError(ENTITY_ID)
        resp = client.delete(f"/api/v1/entities/{ENTITY_ID}")

    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Service guard against a real SQLite session
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS users (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        email VARCHAR(255) NOT NULL UNIQUE,
        hashed_password VARCHAR(255) NOT NULL,
        display_name VARCHAR(255) NOT NULL,
        role VARCHAR(20) NOT NULL DEFAULT 'viewer',
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS entities (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        name VARCHAR(255) NOT NULL,
        legal_type VARCHAR(30) NOT NULL DEFAULT 'limited_company',
        framework VARCHAR(20) NOT NULL DEFAULT 'uk-gaap',
        jurisdiction CHAR(2) NOT NULL DEFAULT 'GB',
        tax_system VARCHAR(16) NOT NULL DEFAULT 'vat',
        accounting_basis VARCHAR(8) NOT NULL DEFAULT 'accrual',
        fiscal_year_start VARCHAR(5) NOT NULL DEFAULT '04-06',
        accounting_reference_date DATE,
        migration_mode BOOLEAN NOT NULL DEFAULT 0,
        inventory_unmanaged BOOLEAN NOT NULL DEFAULT 0,
        vat_registered BOOLEAN NOT NULL DEFAULT 0,
        vat_number VARCHAR(20),
        vat_scheme VARCHAR(10),
        address_line1 VARCHAR(255),
        address_line2 VARCHAR(255),
        city VARCHAR(100),
        postcode VARCHAR(20),
        country VARCHAR(100) NOT NULL DEFAULT 'United Kingdom',
        company_number VARCHAR(20),
        email VARCHAR(255),
        phone VARCHAR(50),
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        ledger_name VARCHAR(64) NOT NULL UNIQUE,
        setup_state VARCHAR(16) NOT NULL DEFAULT 'none',
        created_by CHAR(36) NOT NULL REFERENCES users(id),
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # Issue #9 / migration 042: only ACTIVE companies hold a name.
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ix_entities_name
        ON entities (name) WHERE is_active
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        migration_batch_id CHAR(36),
        reference VARCHAR(14) UNIQUE,
        description TEXT,
        contact_id CHAR(36),
        document_reference VARCHAR(64),
        counterparty_required BOOLEAN NOT NULL DEFAULT 0,
        total_amount INTEGER,
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        exchange_rate_e8 BIGINT,
        base_currency VARCHAR(3),
        status VARCHAR(10) NOT NULL DEFAULT 'draft',
        effective_date DATE,
        idempotency_key CHAR(36) UNIQUE,
        recorded_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


@pytest.fixture
async def db() -> AsyncSession:
    """A real async SQLite session with just the tables this feature uses."""
    engine = create_async_engine(
        "sqlite+aiosqlite://", poolclass=StaticPool
    )

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function(
            "gen_random_uuid", 0, lambda: uuid.uuid4().hex
        )

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as session:
        yield session
    await engine.dispose()


async def _seed_entity(db: AsyncSession, name: str = "Mistake Ltd") -> Entity:
    owner = User(
        id=uuid.uuid4(),
        email=f"owner-{uuid.uuid4().hex[:8]}@acme.test",
        hashed_password="h",
        display_name="Owner",
        role="owner",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(owner)
    await db.commit()

    entity = Entity(
        id=uuid.uuid4(),
        name=name,
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        vat_number=None,
        vat_scheme=None,
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=owner.id,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(entity)
    await db.commit()
    await db.refresh(entity)
    return entity


async def _add_transaction(
    db: AsyncSession, entity: Entity, status: str = "posted"
) -> Transaction:
    transaction = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        status=status,
        currency="GBP",
        total_amount=1200,
        counterparty_required=False,
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(transaction)
    await db.commit()
    return transaction


def _empty_formance():
    return patch(
        "src.services.entity_service.formance_client.list_transactions",
        new_callable=AsyncMock,
        return_value={"cursor": {}, "data": []},
    )


@pytest.mark.asyncio
async def test_service_refuses_a_posted_transaction(db: AsyncSession) -> None:
    """The rule from the report: transactions in the ledger block deletion."""
    entity = await _seed_entity(db)
    await _add_transaction(db, entity, status="posted")

    with pytest.raises(EntityInUseError) as excinfo:
        await EntityService.delete_entity(db, entity.id)

    assert excinfo.value.status_code == 409
    assert "cannot be deleted" in excinfo.value.message
    assert "transactions" in excinfo.value.message
    await db.refresh(entity)
    assert entity.is_active is True  # never flipped


@pytest.mark.asyncio
async def test_service_refuses_a_draft_transaction(db: AsyncSession) -> None:
    """A draft is still a transaction row owned by the company; deleting the
    company would orphan it, so it blocks deletion too."""
    entity = await _seed_entity(db)
    await _add_transaction(db, entity, status="draft")

    with pytest.raises(EntityInUseError):
        await EntityService.delete_entity(db, entity.id)

    await db.refresh(entity)
    assert entity.is_active is True


@pytest.mark.asyncio
async def test_service_refuses_a_formance_only_posting(
    db: AsyncSession,
) -> None:
    """A ledger posting with no Postgres row still blocks (F39 pattern)."""
    entity = await _seed_entity(db)

    with patch(
        "src.services.entity_service.formance_client.list_transactions",
        new_callable=AsyncMock,
        return_value={"cursor": {}, "data": [{"txid": 1}]},
    ):
        with pytest.raises(EntityInUseError):
            await EntityService.delete_entity(db, entity.id)

    await db.refresh(entity)
    assert entity.is_active is True


@pytest.mark.asyncio
async def test_service_formance_unreachable_does_not_block(
    db: AsyncSession,
) -> None:
    """The guard degrades to Postgres when the ledger is unreachable."""
    entity = await _seed_entity(db)

    with patch(
        "src.services.entity_service.formance_client.list_transactions",
        new_callable=AsyncMock,
        side_effect=httpx.ConnectError("connection refused"),
    ):
        deleted = await EntityService.delete_entity(db, entity.id)

    assert deleted.is_active is False


@pytest.mark.asyncio
async def test_service_deletes_an_unused_company(db: AsyncSession) -> None:
    """An unused company disappears from the active list but keeps its row."""
    entity = await _seed_entity(db)

    with _empty_formance():
        deleted = await EntityService.delete_entity(db, entity.id)

    assert deleted.id == entity.id
    assert deleted.is_active is False
    assert await EntityService.list_entities(db) == []
    assert [e.id for e in await EntityService.list_entities(
        db, include_inactive=True
    )] == [entity.id]
    # The audit trail is intact: the row is still readable by id.
    assert await EntityService.get_entity(db, entity.id) is not None


@pytest.mark.asyncio
async def test_service_unknown_or_already_deleted_is_404(
    db: AsyncSession,
) -> None:
    with pytest.raises(EntityNotFoundError):
        await EntityService.delete_entity(db, uuid.uuid4())

    entity = await _seed_entity(db)
    with _empty_formance():
        await EntityService.delete_entity(db, entity.id)

    with pytest.raises(EntityNotFoundError):
        await EntityService.delete_entity(db, entity.id)


@pytest.mark.asyncio
async def test_deleted_company_releases_its_name(db: AsyncSession) -> None:
    """A company created by mistake must be re-creatable under the same name.

    This is what makes the feature usable: the typo case is delete-then-add.
    """
    entity = await _seed_entity(db, name="Mistake Holdings Ltd")
    with _empty_formance():
        await EntityService.delete_entity(db, entity.id)

    replacement = await EntityService.create_entity(
        db,
        EntityCreate(
            name="Mistake Holdings Ltd",
            legal_type="limited_company",
            framework="uk-gaap",
            fiscal_year_start="04-06",
            vat_registered=False,
            currency="GBP",
        ),
        created_by=entity.created_by,
    )

    assert replacement.id != entity.id
    assert replacement.is_active is True
    assert [e.id for e in await EntityService.list_entities(db)] == [
        replacement.id
    ]


@pytest.mark.asyncio
async def test_deleted_company_cannot_be_patched(db: AsyncSession) -> None:
    """A deleted company is not editable (404), so its name cannot sneak
    back into the active partial unique index."""
    entity = await _seed_entity(db)
    with _empty_formance():
        await EntityService.delete_entity(db, entity.id)

    with pytest.raises(EntityNotFoundError):
        await EntityService.update_entity(
            db, entity.id, EntityUpdate(name="Resurrected Ltd")
        )

