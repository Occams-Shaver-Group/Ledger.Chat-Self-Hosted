"""Issue #5 — invoices belong to the company they were issued under.

The reported defect: after forming a second company (a US entity beside the
UK one, USD, Florida), most of the workspace reset to zero — but the Invoices
panel still showed the UK company's GBP invoices.  The invoice LIST had no
entity scope at all: ``GET /api/invoices`` accepted no ``entity_id`` and the
service queried every row in the table, so each company's panel was the union
of every company's invoices.  (Invoice creation, posting and printing were
already entity-scoped by F57; only the list was not.)

This is the exact mirror of issue #6 for contacts: a new company must start
with ZERO invoices, and an invoice issued under one company must never appear
under another.  These tests drive the real async ORM (in-memory SQLite, the
F11/F19 DDL pattern) and the real HTTP route, so the assertion is about what
the Invoices panel actually receives:

* the US company's list contains only the US invoice, the UK company's only
  the UK one — never both;
* ``total`` (the panel's count badge) follows the scope too, so the badge
  cannot promise rows the list does not show;
* a company with no invoices receives an empty book;
* the legacy unscoped listing (no ``entity_id`` at all) still returns every
  row, so a deployment or client that never formed a company is unchanged.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config.database import get_db
from src.index import app
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice, InvoiceLine
from src.models.user import User

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
TODAY = date(2026, 11, 29)
DUE = date(2026, 12, 29)

# ---------------------------------------------------------------------------
# SQLite schema — the columns the ORM reads on the listing path.
#
# ``transactions`` and ``documents`` are needed by Invoice's two correlated
# column properties (transaction_status / pdf_document_id), which the
# listing's SELECT includes.  ``tax_jurisdictions`` is selectin-loaded with
# every line.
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
    """
    CREATE TABLE IF NOT EXISTS transactions (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        reference VARCHAR(14) UNIQUE,
        description TEXT,
        contact_id CHAR(36),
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
    CREATE TABLE IF NOT EXISTS tax_jurisdictions (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        country CHAR(2) NOT NULL,
        state VARCHAR(8),
        locality VARCHAR(64),
        label VARCHAR(120) NOT NULL,
        rate_bp INTEGER NOT NULL,
        recoverable BOOLEAN NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invoices (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        reference VARCHAR(14) UNIQUE,
        contact_id CHAR(36) NOT NULL REFERENCES contacts(id) ON DELETE RESTRICT,
        transaction_id CHAR(36) REFERENCES transactions(id) ON DELETE RESTRICT,
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE RESTRICT,
        status VARCHAR(20) NOT NULL DEFAULT 'draft',
        issue_date DATE NOT NULL,
        due_date DATE NOT NULL,
        subtotal INTEGER NOT NULL,
        vat_total INTEGER NOT NULL,
        total INTEGER NOT NULL,
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        exchange_rate_e8 BIGINT,
        notes TEXT,
        sent_at DATETIME,
        viewed_at DATETIME,
        paid_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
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
    CREATE TABLE IF NOT EXISTS invoice_lines (
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36) NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
        description VARCHAR(500) NOT NULL,
        quantity INTEGER NOT NULL DEFAULT 1,
        unit_price INTEGER NOT NULL,
        vat_rate VARCHAR(120) NOT NULL,
        vat_rate_bp INTEGER,
        tax_jurisdiction_id CHAR(36),
        reverse_charge BOOLEAN NOT NULL DEFAULT 0,
        vat_amount INTEGER NOT NULL DEFAULT 0,
        line_total INTEGER NOT NULL DEFAULT 0,
        revenue_account_code VARCHAR(10),
        inventory_item_id CHAR(36),
        cost_pence INTEGER,
        sort_order INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS credit_notes (
        created_by CHAR(36),
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36) NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
        reference VARCHAR(14),
        contact_id CHAR(36) NOT NULL,
        total INTEGER NOT NULL,
        reason TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS documents (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        filename VARCHAR(255) NOT NULL DEFAULT 'x.pdf',
        content_type VARCHAR(127) NOT NULL DEFAULT 'application/pdf',
        file_size INTEGER NOT NULL DEFAULT 0,
        minio_key VARCHAR(512) NOT NULL DEFAULT '',
        content BLOB,
        content_sha256 VARCHAR(64),
        transaction_id CHAR(36),
        invoice_id CHAR(36) REFERENCES invoices(id) ON DELETE SET NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'uploaded',
        extraction_data TEXT,
        confidence_score FLOAT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


def _engine():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    return engine


def _entity(owner_id, name: str, ledger: str, **overrides) -> Entity:
    values = dict(
        id=uuid.uuid4(),
        name=name,
        legal_type="limited_company",
        framework="uk-gaap",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        fiscal_year_start="04-06",
        vat_registered=False,
        vat_number=None,
        vat_scheme=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="United Kingdom",
        company_number=None,
        email=None,
        phone=None,
        currency="GBP",
        ledger_name=ledger,
        setup_state="complete",
        created_by=owner_id,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    values.update(overrides)
    return Entity(**values)


def _contact(entity_id, name: str) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        entity_id=entity_id,
        type="customer",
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
        status="active",
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _invoice(entity_id, contact_id, *, currency: str, total: int) -> Invoice:
    return Invoice(
        id=uuid.uuid4(),
        reference=None,
        contact_id=contact_id,
        transaction_id=None,
        entity_id=entity_id,
        status="draft",
        issue_date=TODAY,
        due_date=DUE,
        subtotal=total,
        vat_total=0,
        total=total,
        currency=currency,
        notes=None,
        sent_at=None,
        viewed_at=None,
        paid_at=None,
        created_at=NOW,
        updated_at=NOW,
        lines=[
            InvoiceLine(
                id=uuid.uuid4(),
                description="Consulting",
                quantity=1,
                unit_price=total,
                vat_rate="0%",
                vat_rate_bp=0,
                tax_jurisdiction_id=None,
                reverse_charge=False,
                vat_amount=0,
                line_total=total,
                revenue_account_code="4000",
                sort_order=0,
            )
        ],
    )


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
    owner = User(
        id=uuid.uuid4(),
        email=f"owner-{uuid.uuid4().hex[:8]}@issue5.test",
        hashed_password="h",
        display_name="Owner",
        role="owner",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    uk = _entity(owner.id, f"UK Holdings {uuid.uuid4().hex[:6]} Ltd", "entity-uk")
    us = _entity(
        owner.id,
        f"US Widgets {uuid.uuid4().hex[:6]} Inc",
        "entity-us",
        legal_type="llc",
        framework="us-gaap",
        jurisdiction="US",
        tax_system="sales_tax",
        vat_registered=False,
        country="United States",
        currency="USD",
    )
    empty = _entity(
        owner.id,
        f"FL Start-up {uuid.uuid4().hex[:6]} LLC",
        "entity-empty",
        legal_type="llc",
        framework="us-gaap",
        jurisdiction="US",
        tax_system="sales_tax",
        country="United States",
        currency="USD",
    )
    uk_contact = _contact(uk.id, "Harrogate Customer")
    us_contact = _contact(us.id, "Miami Customer")
    uk_invoice = _invoice(uk.id, uk_contact.id, currency="GBP", total=120000)
    us_invoice = _invoice(us.id, us_contact.id, currency="USD", total=50000)

    db.add_all(
        [
            owner,
            uk,
            us,
            empty,
            uk_contact,
            us_contact,
            uk_invoice,
            us_invoice,
        ]
    )
    await db.commit()

    app.dependency_overrides[get_db] = lambda: db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield SimpleNamespace(
                db=db,
                client=client,
                uk=uk,
                us=us,
                empty=empty,
                uk_invoice=uk_invoice,
                us_invoice=us_invoice,
                engine=engine,
            )
    finally:
        app.dependency_overrides.pop(get_db, None)
        await db.close()
        await engine.dispose()


async def _listed(client: AsyncClient, entity_id=None) -> dict:
    params = {"entity_id": str(entity_id)} if entity_id is not None else None
    resp = await client.get("/api/v1/invoices/", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _ids(client: AsyncClient, entity_id=None) -> list[str]:
    body = await _listed(client, entity_id)
    return [inv["id"] for inv in body["invoices"]]


# ---------------------------------------------------------------------------
# The reported symptom
# ---------------------------------------------------------------------------


async def test_a_new_company_does_not_see_the_first_companys_invoices(
    world,
) -> None:
    """Forming the US company must not inherit the UK company's invoices.

    This is the exact report: the workspace reset, the Invoices panel did
    not.  The US company asks for its own scope and must receive only its
    own invoice — never the UK company's GBP one.
    """
    us_ids = await _ids(world.client, world.us.id)

    assert us_ids == [str(world.us_invoice.id)]
    assert str(world.uk_invoice.id) not in us_ids


async def test_each_company_lists_only_its_own_invoices(world) -> None:
    """The UK book keeps the UK invoice; the US book has its own."""
    uk_ids = await _ids(world.client, world.uk.id)

    assert uk_ids == [str(world.uk_invoice.id)]


async def test_the_count_follows_the_scope(world) -> None:
    """``total`` drives the panel badge: it must count the selected book."""
    us_body = await _listed(world.client, world.us.id)
    uk_body = await _listed(world.client, world.uk.id)

    assert us_body["total"] == 1
    assert uk_body["total"] == 1
    assert len(us_body["invoices"]) == us_body["total"]


async def test_a_company_with_no_invoices_starts_empty(world) -> None:
    """The freshly formed FL company's panel is zero — not another's rows."""
    body = await _listed(world.client, world.empty.id)

    assert body["invoices"] == []
    assert body["total"] == 0


async def test_an_unscoped_listing_keeps_the_legacy_global_behaviour(
    world,
) -> None:
    """No ``entity_id`` at all is the pre-#5 listing: every invoice.

    A deployment or client that never formed a company keeps working, and
    the legacy NULL scope is not silently claimed by whichever company
    happens to exist.
    """
    body = await _listed(world.client)

    assert body["total"] == 2
    assert {inv["id"] for inv in body["invoices"]} == {
        str(world.uk_invoice.id),
        str(world.us_invoice.id),
    }
