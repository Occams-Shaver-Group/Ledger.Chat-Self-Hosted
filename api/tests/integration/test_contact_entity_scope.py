"""Issue #6 — contacts belong to the company they were added under.

The reported defect: after forming a second company (a US entity beside the
UK one), the Contacts panel still showed the UK company's suppliers and
customers.  Contacts had no entity scope at all — one global book, rendered
for every company.  Two companies in one group but different countries do
not share a counterparty book, so a new company must start with ZERO
contacts, and a card added under one must never appear under the other.

These tests drive the real async ORM (in-memory SQLite, the F11/F19 DDL
pattern) and the real HTTP routes, so the assertion is about what the
Contacts panel actually receives:

* a card added while the UK company is selected is absent from the US
  company's list and still present in the UK company's;
* a new card is stamped with the company it was added under;
* each company may hold its own card of the same name (uniqueness is per
  company, not global);
* the legacy unscoped listing (no entity at all) still returns the NULL
  scope, so a deployment that never created an entity is unchanged;
* the chat capture path (``find_or_create``) is scoped too: a supplier
  already on the UK books is not silently attached to a US bill.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config.database import Base, get_db
from src.index import app
from src.models.contact import Contact
from src.models.user import User
from src.services.contact_service import ContactService, resolve_counterparty
from src.services.entity_service import EntityService
from src.validators.entity import EntityCreate

# ---------------------------------------------------------------------------
# SQLite schema — the users/entities/accounts/contacts columns the ORM reads
# or the write path fills.  ``contacts.entity_id`` is the column this fix is
# about; it is declared here so the tests exercise the real query predicates.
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
        name VARCHAR(255) NOT NULL UNIQUE,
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
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        code VARCHAR(10) NOT NULL,
        name VARCHAR(255) NOT NULL,
        category VARCHAR(20) NOT NULL,
        type VARCHAR(30) NOT NULL,
        parent_id CHAR(36),
        vat_rate VARCHAR(10),
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS contacts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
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
    # The real schema enforces uniqueness WITHIN a company (migration 039):
    # a card's email/VAT number may repeat in another company, but not in the
    # same one.  The legacy NULL scope stays globally unique.
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_contacts_entity_email "
    "ON contacts (entity_id, email) WHERE entity_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_contacts_entity_vat "
    "ON contacts (entity_id, vat_number) WHERE entity_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_contacts_legacy_email "
    "ON contacts (email) WHERE entity_id IS NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_contacts_legacy_vat "
    "ON contacts (vat_number) WHERE entity_id IS NULL",
]


def _engine():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    return engine


@pytest.fixture
async def world():
    """Two companies in ONE database, plus an HTTP client on the real app."""
    engine = _engine()
    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    db = session_factory()
    now = datetime.now(UTC)
    owner = User(
        id=uuid.uuid4(),
        email=f"owner-{uuid.uuid4().hex[:8]}@issue6.test",
        hashed_password="h",
        display_name="Owner",
        role="owner",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(owner)
    await db.commit()

    uk = await EntityService.create_entity(
        db,
        EntityCreate(name=f"UK Holdings {uuid.uuid4().hex[:6]} Ltd"),
        created_by=owner.id,
    )
    us = await EntityService.create_entity(
        db,
        EntityCreate(
            name=f"US Widgets {uuid.uuid4().hex[:6]} Inc",
            legal_type="llc",
            framework="us-gaap",
            jurisdiction="US",
            tax_system="sales_tax",
        ),
        created_by=owner.id,
    )

    app.dependency_overrides[get_db] = lambda: db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield SimpleNamespace(
                db=db, client=client, uk=uk, us=us, engine=engine
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        await db.close()
        await engine.dispose()


async def _add_contact(client: AsyncClient, **body) -> dict:
    # H2: the selected company travels as the request scope, never as a
    # body field the service would have to trust.
    entity_id = body.pop("entity_id", None)
    params = {"entity_id": entity_id} if entity_id is not None else None
    resp = await client.post("/api/v1/contacts/", json=body, params=params)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _names(client: AsyncClient, entity_id) -> list[str]:
    resp = await client.get(
        "/api/v1/contacts/", params={"entity_id": str(entity_id)}
    )
    assert resp.status_code == 200, resp.text
    return [c["name"] for c in resp.json()["contacts"]]


# ---------------------------------------------------------------------------
# The reported symptom
# ---------------------------------------------------------------------------


async def test_a_second_company_does_not_see_the_first_companys_contacts(
    world,
) -> None:
    """Forming the US company must not inherit the UK company's contacts.

    The UK card is added while the UK company is selected.  The US company's
    Contacts panel asks for its own scope and must receive ZERO rows — this
    is the exact report: "the Contacts section still displays the contacts
    from the UK company".
    """
    await _add_contact(
        world.client,
        name="Ryman Stationery",
        type="supplier",
        entity_id=str(world.uk.id),
    )

    assert await _names(world.client, world.us.id) == []
    assert await _names(world.client, world.uk.id) == ["Ryman Stationery"]


async def test_a_contact_is_stamped_with_the_company_it_was_added_under(
    world,
) -> None:
    """The US company's own card carries the US scope, not the UK one."""
    created = await _add_contact(
        world.client,
        name="Globex",
        type="customer",
        entity_id=str(world.us.id),
    )

    assert created["entity_id"] == str(world.us.id)
    assert await _names(world.client, world.us.id) == ["Globex"]
    assert await _names(world.client, world.uk.id) == []


async def test_the_same_name_may_exist_once_per_company(world) -> None:
    """Uniqueness is per company: the US book may have its own "Acme"."""
    await _add_contact(
        world.client, name="Acme", type="supplier", entity_id=str(world.uk.id)
    )
    await _add_contact(
        world.client, name="Acme", type="supplier", entity_id=str(world.us.id)
    )

    assert await _names(world.client, world.uk.id) == ["Acme"]
    assert await _names(world.client, world.us.id) == ["Acme"]


async def test_a_scoped_edit_cannot_touch_another_companys_contact(world) -> None:
    """The UK card is not readable or editable through the US scope."""
    uk_contact = await _add_contact(
        world.client,
        name="UK Only Supplier",
        type="supplier",
        entity_id=str(world.uk.id),
    )

    patch = await world.client.patch(
        f"/api/v1/contacts/{uk_contact['id']}",
        params={"entity_id": str(world.us.id)},
        json={"phone": "0000"},
    )
    assert patch.status_code == 404

    get = await world.client.get(
        f"/api/v1/contacts/{uk_contact['id']}",
        params={"entity_id": str(world.us.id)},
    )
    assert get.status_code == 404


async def test_a_merge_cannot_cross_companies(world) -> None:
    """A merge moves EVERY reference — including the other company's books —
    so the two cards must belong to one company."""
    uk_card = await _add_contact(
        world.client,
        name="Ryman UK",
        type="supplier",
        entity_id=str(world.uk.id),
    )
    us_card = await _add_contact(
        world.client,
        name="Ryman US",
        type="supplier",
        entity_id=str(world.us.id),
    )

    # Through the UK scope the US card is not even visible: 404.
    scoped = await world.client.post(
        f"/api/v1/contacts/{uk_card['id']}/merge",
        params={"entity_id": str(world.uk.id)},
        json={"source_id": us_card["id"]},
    )
    assert scoped.status_code == 404

    # Unscoped in a multi-company deployment is now a 409: the caller must
    # say which book, so no cross-company merge is attempted at all.
    unscoped = await world.client.post(
        f"/api/v1/contacts/{uk_card['id']}/merge",
        json={"source_id": us_card["id"]},
    )
    assert unscoped.status_code == 409
    assert unscoped.json()["detail"]["type"] == "ambiguous_entity"


# ---------------------------------------------------------------------------
# The chat capture path is scoped too
# ---------------------------------------------------------------------------


async def test_find_or_create_does_not_attach_across_companies(world) -> None:
    """A US bill for "Ryman" must not resolve to the UK company's Ryman card."""
    uk_contact = await _add_contact(
        world.client,
        name="Ryman",
        type="supplier",
        entity_id=str(world.uk.id),
    )

    us_contact, created = await ContactService.find_or_create(
        world.db,
        name="Ryman",
        type="supplier",
        entity_id=world.us.id,
    )

    assert created is True
    assert str(us_contact.id) != uk_contact["id"]
    assert us_contact.entity_id == world.us.id

    # The UK card is untouched, and each book has exactly one Ryman.
    uk_ids = [
        str(c.id)
        for c in (
            await world.db.execute(
                select(Contact).where(Contact.entity_id == world.uk.id)
            )
        ).scalars()
    ]
    assert uk_ids == [uk_contact["id"]]


async def test_the_counterparty_resolver_is_scoped(world) -> None:
    """``resolve_counterparty`` creates in the caller's company, not globally."""
    await _add_contact(
        world.client,
        name="Cash",
        type="other",
        entity_id=str(world.uk.id),
    )

    contact, created = await resolve_counterparty(
        world.db, "Cash", entity_id=world.us.id
    )

    assert created is True
    assert contact.entity_id == world.us.id


# ---------------------------------------------------------------------------
# Backward compatibility: the legacy NULL scope is unchanged
# ---------------------------------------------------------------------------


async def test_an_unscoped_request_is_refused_in_a_multi_entity_deployment(world) -> None:
    """H2: with several active companies, no request scope is a 409.

    The previous contract let an unscoped create write a NULL row and an
    unscoped list read every company's rows. Both are now refused; a legacy
    deployment with no companies keeps the NULL scope (unit-tested in
    test_contact_entity_scope.py), and a scoped request behaves normally.
    """
    created = await world.client.post(
        "/api/v1/contacts/",
        json={"name": "Legacy Supplier", "type": "supplier"},
    )
    assert created.status_code == 409
    assert created.json()["detail"]["type"] == "ambiguous_entity"

    # An unscoped read is refused too: it must never fall through to every
    # company's rows. A deployment with no companies still keeps the legacy
    # NULL scope.
    listing = await world.client.get("/api/v1/contacts/")
    assert listing.status_code == 409
    assert listing.json()["detail"]["type"] == "ambiguous_entity"

    await _add_contact(
        world.client,
        name="UK Supplier",
        type="supplier",
        entity_id=str(world.uk.id),
    )
    assert await _names(world.client, world.uk.id) == ["UK Supplier"]
    assert await _names(world.client, world.us.id) == []
