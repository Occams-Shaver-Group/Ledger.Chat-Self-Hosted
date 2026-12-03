"""F57 — a chat sale becomes an invoice (one sale, one document, one number).

The reported defect: *"I just sold £1,000 of web development to ASYS.co.me,
due in 30 days"* produced the correct DR/CR — and no invoice. Approval posted
a bare ledger transaction, so nothing was numbered ``INV-YYYY-NNNN``, nothing
could be printed or sent, and the Invoices panel stayed empty.

F57 unifies the two models: the chat's sale creates an **Invoice draft** (one
line, its own revenue account, the entity scope, the customer's PO reference),
its preview is ``InvoiceService.preview_invoice`` — the same builder approval
posts — and approval runs the invoice flow (number, gate, post once). A
request describing more than one line is answered with a clarification.

Runs against a real in-memory SQLite session (the codebase's hand-written DDL
pattern for PostgreSQL-native models), with the real orchestrator, contact
service, invoice service, transaction service and approval gate. WeasyPrint
cannot run on this machine, so the document is asserted on the rendered HTML.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.constructors import CONSTRUCTORS
from src.constructors.facts import parse_facts
from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice, InvoiceLine
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.services.invoice_service import (
    InvoiceService,
    InvoiceServiceError,
    payment_terms_due_date,
)
from src.services.orchestrator import orchestrate_message
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
TODAY = date(2026, 11, 29)

# ---------------------------------------------------------------------------
# SQLite schema — only the tables these paths touch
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
    CREATE UNIQUE INDEX IF NOT EXISTS uq_accounts_entity_code
        ON accounts (entity_id, code) WHERE entity_id IS NOT NULL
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
    CREATE TABLE IF NOT EXISTS postings (
        created_by CHAR(36),
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        transaction_id CHAR(36) NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
        account_id CHAR(36) NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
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
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        posting_id CHAR(36) NOT NULL REFERENCES postings(id) ON DELETE CASCADE,
        vat_rate VARCHAR(10) NOT NULL,
        vat_amount INTEGER NOT NULL,
        net_amount INTEGER NOT NULL,
        vat_type VARCHAR(6) NOT NULL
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
    CREATE TABLE IF NOT EXISTS credit_note_lines (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        credit_note_id CHAR(36) NOT NULL
            REFERENCES credit_notes(id) ON DELETE CASCADE,
        invoice_line_id CHAR(36) REFERENCES invoice_lines(id) ON DELETE RESTRICT,
        item_id CHAR(36),
        description VARCHAR(500) NOT NULL,
        quantity INTEGER NOT NULL,
        unit_price INTEGER NOT NULL,
        vat_rate VARCHAR(120) NOT NULL,
        net_pence INTEGER NOT NULL,
        vat_pence INTEGER NOT NULL,
        cost_pence INTEGER NOT NULL DEFAULT 0,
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
    """
    CREATE TABLE IF NOT EXISTS bill_settlements (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        bill_transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        payment_transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        amount_base INTEGER NOT NULL,
        ap_base INTEGER NOT NULL,
        fx_difference INTEGER NOT NULL,
        settled_on DATE NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_bill_settlements_entity_id
        ON bill_settlements(entity_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS bill_fx_revaluations (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        bill_transaction_id CHAR(36) NOT NULL
            REFERENCES transactions(id) ON DELETE RESTRICT,
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        period_end DATE NOT NULL,
        currency VARCHAR(3) NOT NULL,
        closing_rate_e8 BIGINT NOT NULL,
        carrying_base INTEGER NOT NULL,
        revalued_base INTEGER NOT NULL,
        fx_difference INTEGER NOT NULL,
        revaluation_transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        reversal_transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (bill_transaction_id, period_end)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_bill_fx_revaluations_entity_period
        ON bill_fx_revaluations(entity_id, period_end)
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
    CREATE TABLE IF NOT EXISTS fx_revaluations (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36) NOT NULL
            REFERENCES invoices(id) ON DELETE CASCADE,
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        period_end DATE NOT NULL,
        currency VARCHAR(3) NOT NULL,
        closing_rate_e8 BIGINT NOT NULL,
        carrying_base INTEGER NOT NULL,
        revalued_base INTEGER NOT NULL,
        fx_difference INTEGER NOT NULL,
        revaluation_transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        reversal_transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (invoice_id, period_end)
    )
    """,
]

#: The chat's single-line sale, exactly as the F57 prompt asks for it.
SALE_RAW = (
    '{"skill_id": "sales-invoice", "facts": {'
    '"customer_name": "ASYS.co.me", "invoice_ref": "PO-ASYS-77", '
    '"invoice_date": "2026-11-29", "description": "Web development", '
    '"net_pence": 100000, "vat_rate": "20%", '
    '"revenue_account_code": "4010"}}'
)

#: Two line items — the chat must ask, never compress them.
MULTI_LINE_RAW = (
    '{"skill_id": "sales-invoice", "facts": {'
    '"customer_name": "ASYS.co.me", "invoice_date": "2026-11-29", '
    '"lines": ['
    '{"description": "Web development", "net_pence": 100000, '
    '"vat_rate": "20%", "revenue_account_code": "4010"}, '
    '{"description": "Hosting", "net_pence": 20000, '
    '"vat_rate": "20%", "revenue_account_code": "4000"}]}}'
)


# ---------------------------------------------------------------------------
# World
# ---------------------------------------------------------------------------


def _fake_llm(raw: str):
    async def transport(system_prompt: str, user_message: str) -> str:
        return raw

    return transport


def _entity(owner_id: uuid.UUID, name: str, ledger: str) -> Entity:
    return Entity(
        id=uuid.uuid4(),
        name=name,
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        vat_number="GB123456789",
        vat_scheme="standard",
        address_line1="12 High Street",
        address_line2=None,
        city="Harrogate",
        postcode="HG1 1AA",
        country="United Kingdom",
        company_number="01234567",
        email="hello@harrogatejoinery.test",
        phone="01423 000000",
        currency="GBP",
        ledger_name=ledger,
        setup_state="complete",
        created_by=owner_id,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _account(
    entity_id: uuid.UUID, code: str, name: str, category: str, type_: str
) -> Account:
    return Account(
        id=uuid.uuid4(),
        entity_id=entity_id,
        code=code,
        name=name,
        category=category,
        type=type_,
        parent_id=None,
        vat_rate=None,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _coa(entity_id: uuid.UUID) -> list[Account]:
    return [
        _account(entity_id, "1100", "Accounts Receivable", "Asset", "CurrentAsset"),
        _account(entity_id, "4000", "Sales Revenue", "Revenue", "Revenue"),
        _account(entity_id, "4010", "Web Development", "Revenue", "Revenue"),
        _account(entity_id, "2210", "VAT Output", "Liability", "CurrentLiability"),
    ]


def _customer(entity_id: uuid.UUID | None = None) -> Contact:
    return Contact(
        id=uuid.uuid4(),
        entity_id=entity_id,
        type="customer",
        name="ASYS.co.me",
        company=None,
        email=None,
        phone=None,
        address_line1="1 Mill Lane",
        address_line2=None,
        city="Leeds",
        postcode="LS1 1AA",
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


async def _make_world(*, entities: int = 1) -> SimpleNamespace:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )
    db = factory()

    owner = User(
        id=uuid.uuid4(),
        email="owner@harrogatejoinery.test",
        hashed_password="x",
        display_name="owner",
        role="owner",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    first = _entity(owner.id, "Harrogate Joinery Ltd", "entity-f57-a")
    second = _entity(owner.id, "Harrogate Joinery (Leeds) Ltd", "entity-f57-b")
    if entities == 1:
        second.is_active = False
    accounts = _coa(first.id) + (_coa(second.id) if entities == 2 else [])
    customer = _customer(first.id)

    db.add_all([owner, first, second, customer, *accounts])
    await db.commit()

    return SimpleNamespace(
        db=db,
        engine=engine,
        owner=owner,
        entity=first,
        other_entity=second,
        customer=customer,
        accounts={a.code: a for a in accounts if a.entity_id == first.id},
        other_accounts={a.code: a for a in accounts if a.entity_id == second.id},
    )


@pytest.fixture
async def world():
    w = await _make_world()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


@pytest.fixture
async def two_entity_world():
    w = await _make_world(entities=2)
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _count(db: AsyncSession, model) -> int:
    return (await db.execute(select(func.count()).select_from(model))).scalar_one()


def _legs_map(legs) -> dict[str, tuple[int, int]]:
    """(code → (debit, credit)), summing legs so VAT grouping cannot matter."""
    totals: dict[str, list[int]] = {}
    for leg in legs:
        entry = totals.setdefault(leg[0], [0, 0])
        entry[0] += leg[1]
        entry[1] += leg[2]
    return {code: (debit, credit) for code, (debit, credit) in totals.items()}


async def _posting_rows(db: AsyncSession, transaction_id: uuid.UUID):
    rows = (
        await db.execute(
            select(Posting).where(Posting.transaction_id == transaction_id)
        )
    ).scalars().all()
    accounts = {
        a.id: a.code
        for a in (
            await db.execute(
                select(Account).where(
                    Account.id.in_({p.account_id for p in rows})
                )
            )
        ).scalars().all()
    }
    return [(accounts[p.account_id], p.debit_amount, p.credit_amount) for p in rows]


# ---------------------------------------------------------------------------
# 1. The chat's single-line sale becomes an invoice
# ---------------------------------------------------------------------------


async def test_chat_sale_creates_an_invoice_draft_with_one_line(world) -> None:
    """A sale captured in words is an Invoice draft — not a ledger draft.

    One line, on the stated revenue account, scoped to the entity, with the
    customer's PO reference kept, and NO transaction anywhere: nothing is on
    the ledger until the invoice is approved.
    """
    db = world.db

    result = await orchestrate_message(
        db,
        "I just sold £1,000 of web development to ASYS.co.me, due in 30 days",
        llm=_fake_llm(SALE_RAW),
    )

    assert result.status == "preview", result.error
    assert result.skill_id == "sales-invoice"
    assert result.invoice_id is not None
    assert result.transaction_id is None
    assert result.total_pence == 120000
    # The preview legs are the invoice's own: AR gross / revenue / VAT.
    assert [
        (leg.code, leg.debit_pence, leg.credit_pence) for leg in result.legs
    ] == [
        ("1100", 120000, 0),
        ("4010", 0, 100000),
        ("2210", 0, 20000),
    ]
    assert result.contact["name"] == "ASYS.co.me"

    invoice = await db.get(Invoice, result.invoice_id)
    assert invoice is not None
    assert invoice.status == "draft"
    assert invoice.transaction_id is None
    assert invoice.entity_id == world.entity.id
    assert invoice.contact_id == world.customer.id
    assert invoice.subtotal == 100000 and invoice.vat_total == 20000
    assert len(invoice.lines) == 1
    line = invoice.lines[0]
    assert line.description == "Web development"
    assert line.quantity == 1 and line.unit_price == 100000
    assert line.vat_rate == "20%" and line.vat_amount == 20000
    assert line.revenue_account_code == "4010"
    # DUE DATE: the stated 30 days, from the contact's terms.
    assert invoice.due_date == TODAY + timedelta(days=30)
    assert invoice.notes == "Customer PO: PO-ASYS-77"

    assert await _count(db, Transaction) == 0
    assert await _count(db, Posting) == 0


async def test_chat_sale_approves_through_the_invoice_flow_and_posts_once(
    world,
) -> None:
    """Approve → INV-YYYY-NNNN, the journal posts exactly once, the panel
    lists it, and the document prints the customer's PO reference."""
    db = world.db

    result = await orchestrate_message(
        db, "Sold £1,000 of web development to ASYS.co.me", llm=_fake_llm(SALE_RAW)
    )
    assert result.status == "preview", result.error

    outcome = await InvoiceService.approve_invoice(db, result.invoice_id, None)
    assert outcome["status"] == "posted"
    assert re.fullmatch(r"INV-\d{4}-\d{4}", outcome["reference"]), outcome
    transaction_id = outcome["transaction_id"]

    # Posted exactly once: one posted transaction, three postings.
    assert await _count(db, Transaction) == 1
    rows = await _posting_rows(db, transaction_id)
    assert _legs_map(rows) == {
        "1100": (120000, 0),
        "4010": (0, 100000),
        "2210": (0, 20000),
    }
    assert len(rows) == 3

    # A second approve is a no-op — the number and the posting are not
    # reissued (and the trap of numbering after the early return is escaped
    # because the first approval numbered it).
    again = await InvoiceService.approve_invoice(db, result.invoice_id, None)
    assert again["status"] == "posted"
    assert again["reference"] == outcome["reference"]
    assert again["transaction_id"] == transaction_id
    assert await _count(db, Transaction) == 1
    posted_rows = await _posting_rows(db, transaction_id)
    assert len(posted_rows) == 3

    # The panel's list shows it, by its issued number.
    listed, total = await InvoiceService.list_invoices(db)
    assert total == 1
    assert listed[0].id == result.invoice_id
    assert listed[0].reference == outcome["reference"]

    # The document prints the PO reference and names the seller.
    invoice = await db.get(Invoice, result.invoice_id)
    html = await InvoiceService.render_invoice_html(db, invoice)
    assert "PO-ASYS-77" in html
    assert "Harrogate Joinery Ltd" in html
    assert "ASYS.co.me" in html

    # ... and the PDF route's draft path renders that same document
    # (WeasyPrint cannot run here, so the writer seam is replaced).
    captured: dict[str, str] = {}

    def _fake_pdf_writer(value: str) -> bytes:
        captured["html"] = value
        return b"%PDF-1.4 fake"

    monkeypatch_target = "src.services.invoice_service.render_pdf_bytes"
    from unittest.mock import patch

    with patch(monkeypatch_target, _fake_pdf_writer):
        pdf_bytes, source = await InvoiceService.get_invoice_pdf(
            db, result.invoice_id
        )
    assert source == "rendered"
    assert pdf_bytes.startswith(b"%PDF")
    assert "PO-ASYS-77" in captured["html"]


async def test_chat_sale_without_a_po_reference_has_no_notes(world) -> None:
    """The PO reference is optional: absent, the invoice carries no notes."""
    raw = SALE_RAW.replace('"invoice_ref": "PO-ASYS-77", ', "")
    result = await orchestrate_message(
        world.db, "Sold £1,000 of web development to ASYS.co.me", llm=_fake_llm(raw)
    )
    assert result.status == "preview", result.error
    invoice = await world.db.get(Invoice, result.invoice_id)
    assert invoice.notes is None
    assert invoice.due_date == TODAY + timedelta(days=30)


# ---------------------------------------------------------------------------
# 2. More than one line → clarification, nothing created
# ---------------------------------------------------------------------------


async def test_multi_line_chat_request_is_a_clarification(world) -> None:
    """A request describing more than one line is asked about — no invoice,
    no transaction, and the customer's words are not compressed."""
    db = world.db

    result = await orchestrate_message(
        db,
        "Sold £1,000 of web development and £200 of hosting to ASYS.co.me",
        llm=_fake_llm(MULTI_LINE_RAW),
    )

    assert result.status == "error", result
    assert result.error["type"] == "clarification"
    assert "Invoices tab" in result.error["message"]
    assert result.invoice_id is None
    assert result.transaction_id is None
    assert await _count(db, Invoice) == 0
    assert await _count(db, Transaction) == 0


# ---------------------------------------------------------------------------
# 3. The panel path — two lines, different accounts, no drift
# ---------------------------------------------------------------------------


async def test_two_line_invoice_posts_one_credit_leg_per_account(world) -> None:
    """A hand-made invoice with two revenue accounts credits each of them,
    and what the preview showed is exactly what approval posted."""
    db = world.db

    created = await InvoiceService.create_invoice(
        db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            lines=[
                InvoiceLineCreate(
                    description="Web development",
                    quantity=1,
                    unit_price=33333,
                    vat_rate="5%",
                    revenue_account_code="4010",
                ),
                InvoiceLineCreate(
                    description="Consultancy",
                    quantity=1,
                    unit_price=9999,
                    vat_rate="20%",
                    revenue_account_code="4000",
                ),
            ],
        ),
    )

    preview = await InvoiceService.preview_invoice(db, created.id)
    assert preview["balanced"] is True
    assert preview["subtotal"] == 43332
    # 5% floors to 1666, 20% floors to 1999 — integer pence, per line.
    assert preview["vat_total"] == 3665
    assert preview["total"] == 46997

    # The per-line account survives the response validators (pydantic v2
    # drops an undeclared kwarg silently — the round-trip is the test).
    fetched = await InvoiceService.get_invoice(db, created.id)
    assert [line.revenue_account_code for line in fetched.lines] == ["4010", "4000"]

    preview_map = _legs_map(
        [
            (leg["account_code"], leg["debit_pence"], leg["credit_pence"])
            for leg in preview["legs"]
        ]
    )
    assert preview_map == {
        "1100": (46997, 0),
        "4010": (0, 33333),
        "4000": (0, 9999),
        "2210": (0, 3665),
    }
    # Two DISTINCT revenue accounts → two credit legs, not one 4000.
    revenue_legs = [leg for leg in preview["legs"] if leg["account_code"] in ("4000", "4010")]
    assert len(revenue_legs) == 2

    outcome = await InvoiceService.approve_invoice(db, created.id, None)
    assert outcome["status"] == "posted"
    assert _legs_map(await _posting_rows(db, outcome["transaction_id"])) == preview_map


async def test_rounding_parity_with_the_old_constructor(world) -> None:
    """The same figures through ``sales_invoice`` (the pre-F57 constructor)
    and through the invoice produce identical legs, penny for penny.

    The constructor emits one VAT leg per rate while the invoice posts one
    total VAT leg (as it always has), so the comparison aggregates by
    account — the amounts are what must not drift, and ``_calculate_vat``
    floors per line exactly like ``_vat_for_line``.
    """
    db = world.db
    lines = [
        # Awkward nets: flooring is where a second VAT implementation drifts.
        ("Web development", 33333, "5%", "4010"),
        ("Consultancy", 9999, "20%", "4000"),
        ("Retainer", 123457, "20%", "4000"),
        ("Support", 19999, "5%", "4010"),
    ]

    created = await InvoiceService.create_invoice(
        db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            lines=[
                InvoiceLineCreate(
                    description=description,
                    quantity=1,
                    unit_price=net,
                    vat_rate=rate,
                    revenue_account_code=code,
                )
                for description, net, rate, code in lines
            ],
        ),
    )
    preview = await InvoiceService.preview_invoice(db, created.id)
    invoice_map = _legs_map(
        [
            (leg["account_code"], leg["debit_pence"], leg["credit_pence"])
            for leg in preview["legs"]
        ]
    )

    facts = parse_facts(
        "sales-invoice",
        {
            "customer_name": "ASYS.co.me",
            "invoice_date": "2026-11-29",
            "lines": [
                {
                    "description": description,
                    "net_pence": net,
                    "vat_rate": rate,
                    "revenue_account_code": code,
                }
                for description, net, rate, code in lines
            ],
        },
    )
    entry = CONSTRUCTORS["sales-invoice"](
        facts,
        {
            "1100": "Asset (CurrentAsset)",
            "4000": "Revenue (Revenue)",
            "4010": "Revenue (Revenue)",
            "2210": "Liability (CurrentLiability)",
        },
    )
    constructor_map = _legs_map(
        [(leg.account, leg.debit_amount, leg.credit_amount) for leg in entry.legs]
    )

    assert invoice_map == constructor_map


# ---------------------------------------------------------------------------
# 4. Entity scoping
# ---------------------------------------------------------------------------


async def test_two_active_entities_refuse_an_unscoped_invoice(
    two_entity_world,
) -> None:
    """An unscoped create on a multi-entity book is the existing 409 — never a
    silent posting to the wrong company. An explicit entity works."""
    db = two_entity_world.db

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.create_invoice(
            db,
            InvoiceCreate(
                contact_id=two_entity_world.customer.id,
                issue_date=TODAY,
                due_date=TODAY + timedelta(days=30),
                lines=[
                    InvoiceLineCreate(
                        description="Web development",
                        unit_price=1000,
                        vat_rate="20%",
                        revenue_account_code="4010",
                    )
                ],
            ),
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.error_type == "ambiguous_invoice_entity"

    created = await InvoiceService.create_invoice(
        db,
        InvoiceCreate(
            contact_id=two_entity_world.customer.id,
            entity_id=two_entity_world.other_entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            lines=[
                InvoiceLineCreate(
                    description="Web development",
                    unit_price=1000,
                    vat_rate="20%",
                    revenue_account_code="4010",
                )
            ],
        ),
    )
    assert created.entity_id == two_entity_world.other_entity.id

    preview = await InvoiceService.preview_invoice(db, created.id)
    used_accounts = {
        leg["account_code"] for leg in preview["legs"]
    }
    assert used_accounts == {"1100", "4010", "2210"}
    # The preview resolved the SECOND entity's chart, not the first's.
    assert preview["legs"][0]["account_name"] == "Accounts Receivable"
    other_codes = {
        a.id for a in two_entity_world.other_accounts.values()
    }
    postings = await InvoiceService.build_invoice_postings(
        db, await db.get(Invoice, created.id)
    )
    assert {p.account_id for p in postings} <= other_codes

    outcome = await InvoiceService.approve_invoice(db, created.id, None)
    assert outcome["status"] == "posted"
    transaction = await db.get(Transaction, outcome["transaction_id"])
    assert transaction.entity_id == two_entity_world.other_entity.id


async def test_legacy_unscoped_invoice_still_approves_and_prints(world) -> None:
    """An invoice row from before migration 034 (entity_id NULL) falls back to
    the single active entity: it still approves and still prints."""
    db = world.db
    invoice_id = uuid.uuid4()
    legacy = Invoice(
        id=invoice_id,
        reference=None,
        contact_id=world.customer.id,
        transaction_id=None,
        entity_id=None,
        status="draft",
        issue_date=TODAY,
        due_date=TODAY + timedelta(days=30),
        subtotal=50000,
        vat_total=10000,
        total=60000,
        currency="GBP",
        notes=None,
        sent_at=None,
        viewed_at=None,
        paid_at=None,
        created_at=NOW,
        updated_at=NOW,
        lines=[
            InvoiceLine(
                id=uuid.uuid4(),
                invoice_id=invoice_id,
                description="Legacy sale",
                quantity=1,
                unit_price=50000,
                vat_rate="20%",
                vat_amount=10000,
                line_total=60000,
                revenue_account_code=None,
                sort_order=0,
            )
        ],
    )
    db.add(legacy)
    await db.commit()

    preview = await InvoiceService.preview_invoice(db, invoice_id)
    assert preview["balanced"] is True
    # NULL revenue account falls back to 4000.
    assert ("4000" in [leg["account_code"] for leg in preview["legs"]])

    outcome = await InvoiceService.approve_invoice(db, invoice_id, None)
    assert outcome["status"] == "posted"
    assert re.fullmatch(r"INV-\d{4}-\d{4}", outcome["reference"])

    html = await InvoiceService.render_invoice_html(db, legacy)
    assert "Harrogate Joinery Ltd" in html


# ---------------------------------------------------------------------------
# The due date rule (used when the message names no due date)
# ---------------------------------------------------------------------------


def test_payment_terms_due_date() -> None:
    assert payment_terms_due_date(TODAY, "Net 30") == TODAY + timedelta(days=30)
    assert payment_terms_due_date(TODAY, "Net 7") == TODAY + timedelta(days=7)
    assert payment_terms_due_date(TODAY, "Due on Receipt") == TODAY
    assert payment_terms_due_date(TODAY, None) == TODAY + timedelta(days=30)
    assert payment_terms_due_date(TODAY, "nonsense") == TODAY + timedelta(days=30)


@pytest.mark.asyncio
async def test_a_zero_net_sale_is_refused_before_a_draft_exists() -> None:
    """A sale of nothing is not a sale — and must not leave an unpostable draft.

    The invoice path had no equivalent of the constructor's `net_pence > 0`
    guard, so zero legs failed inside the posting builder (an unconverted
    pydantic error) after the Invoice row had been created.
    """
    world = await _make_world()
    try:
        result = await orchestrate_message(
            world.db,
            "I sold some web development to ASYS.co.me",
            llm=_fake_llm(SALE_RAW.replace('"net_pence": 100000', '"net_pence": 0')),
        )
        assert result.status == "error"
        assert result.error["type"] == "invalid_amount"
        assert "positive" in result.error["message"]

        from src.models.invoice import Invoice

        invoices = (await world.db.execute(select(Invoice))).scalars().all()
        assert invoices == []
    finally:
        await world.db.close()
        await world.engine.dispose()
