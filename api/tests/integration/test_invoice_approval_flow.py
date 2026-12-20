"""F55 — an invoice's DR/CR goes through the approval workflow, and send issues.

Before F55, ``send_invoice`` numbered the invoice, posted its journal DIRECTLY
through ``TransactionService.post_transaction`` (bypassing ``ensure_approved``)
and archived the PDF: an invoice skipped approvals entirely, and "approve" and
"issue" were the same click. Now:

  create → preview (the DR/CR) → approve (number + gate + post) → send (issue).

These tests run against a real in-memory SQLite session (hand-written DDL, the
codebase's established pattern for PostgreSQL-specific types), with the real
``ensure_approved`` gate, the real ``ApprovalService``, the real
``TransactionService`` and the real ``InvoiceService``. WeasyPrint cannot run on
this machine, so the HTML → PDF writer is patched with a minimal but genuinely
valid PDF; everything up to and including the HTML is exercised for real.

Idempotency is the crux, so the three paths are proven by counting POSTED
postings: below the threshold (approve twice), pending (retry while pending),
and pending-then-granted (approve the request, then approve the invoice).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice, InvoiceLine
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.services.approval_service import ApprovalService
from src.services.invoice_service import (
    InvoiceAlreadyPostedError,
    InvoiceNotApprovedError,
    InvoiceService,
)
from src.services.transaction_service import (
    TransactionOwnedByInvoiceError,
    TransactionService,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
TODAY = date(2026, 11, 28)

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
    """
    CREATE TABLE IF NOT EXISTS postings (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        transaction_id CHAR(36) NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
        account_id CHAR(36) NOT NULL REFERENCES accounts(id) ON DELETE RESTRICT,
        debit_amount INTEGER NOT NULL DEFAULT 0,
        credit_amount INTEGER NOT NULL DEFAULT 0,
        description TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vat_lines (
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
        invoice_id CHAR(36) NOT NULL UNIQUE
            REFERENCES invoices(id) ON DELETE CASCADE,
        transaction_id CHAR(36) NOT NULL UNIQUE
            REFERENCES transactions(id) ON DELETE RESTRICT,
        entity_id CHAR(36) REFERENCES entities(id) ON DELETE SET NULL,
        amount_base INTEGER NOT NULL,
        ar_base INTEGER NOT NULL,
        fx_difference INTEGER NOT NULL,
        settled_on DATE NOT NULL,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invoice_lines (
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
        sort_order INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS credit_notes (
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
        filename VARCHAR(255) NOT NULL,
        content_type VARCHAR(127) NOT NULL,
        file_size INTEGER NOT NULL,
        minio_key VARCHAR(512) NOT NULL,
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
    CREATE TABLE IF NOT EXISTS approval_settings (
        id INTEGER PRIMARY KEY NOT NULL,
        dual_approval_enabled BOOLEAN NOT NULL DEFAULT 0,
        dual_approval_threshold_pence INTEGER NOT NULL DEFAULT 50000,
        updated_by CHAR(36),
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    INSERT OR IGNORE INTO approval_settings
        (id, dual_approval_enabled, dual_approval_threshold_pence)
    VALUES (1, 0, 50000)
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_requests (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        transaction_id CHAR(36) REFERENCES transactions(id) ON DELETE SET NULL,
        invoice_id CHAR(36),
        vat_return_id CHAR(36),
        status VARCHAR(20) NOT NULL DEFAULT 'pending',
        requested_by CHAR(36) NOT NULL REFERENCES users(id),
        current_level INTEGER NOT NULL DEFAULT 1,
        total_levels INTEGER NOT NULL DEFAULT 1,
        reason TEXT,
        threshold_amount INTEGER NOT NULL DEFAULT 0,
        approval_mode VARCHAR(16) NOT NULL DEFAULT 'single',
        solo_approver BOOLEAN NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_steps (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        approval_request_id CHAR(36) NOT NULL
            REFERENCES approval_requests(id) ON DELETE CASCADE,
        level INTEGER NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'pending',
        approver_id CHAR(36),
        comment TEXT,
        decided_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS period_locks (
        entity_id CHAR(36) PRIMARY KEY NOT NULL
            REFERENCES entities(id) ON DELETE RESTRICT,
        locked_through DATE,
        close_id CHAR(36),
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_period_locks_close_id
        ON period_locks(close_id)
    """,
]


# ---------------------------------------------------------------------------
# A minimal, genuinely valid PDF (used in place of WeasyPrint)
# ---------------------------------------------------------------------------


def _minimal_pdf(text_line: str) -> bytes:
    """One-page PDF carrying ``text_line`` as visible Helvetica text."""
    stream = f"BT /F1 14 Tf 72 760 Td ({text_line}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream
        + b"\nendstream",
    ]
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objects) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _pdf_for_html(html: str) -> bytes:
    """Stand-in for WeasyPrint: embed the reference the HTML carries."""
    match = re.search(r"INV-\d{4}-\d{4}", html)
    return _minimal_pdf(match.group(0) if match else "DRAFT")


# ---------------------------------------------------------------------------
# World
# ---------------------------------------------------------------------------


def _user(role: str, email: str) -> User:
    return User(
        id=uuid.uuid4(),
        email=email,
        hashed_password="x",
        display_name=email.split("@")[0],
        role=role,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _entity(owner_id: uuid.UUID) -> Entity:
    return Entity(
        id=uuid.uuid4(),
        name="Harrogate Joinery Ltd",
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
        ledger_name="entity-f55",
        setup_state="complete",
        created_by=owner_id,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _account(entity_id: uuid.UUID, code: str, name: str, category: str, type_: str) -> Account:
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


def _invoice(
    contact_id: uuid.UUID,
    *,
    subtotal: int,
    vat_total: int,
    line_vat: int | None = None,
) -> Invoice:
    invoice_id = uuid.uuid4()
    return Invoice(
        id=invoice_id,
        reference=None,
        contact_id=contact_id,
        transaction_id=None,
        status="draft",
        issue_date=TODAY,
        due_date=TODAY,
        subtotal=subtotal,
        vat_total=vat_total,
        total=subtotal + vat_total,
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
                description="Fitted wardrobe",
                quantity=1,
                unit_price=subtotal,
                vat_rate="20%",
                vat_amount=vat_total if line_vat is None else line_vat,
                line_total=subtotal + (vat_total if line_vat is None else line_vat),
                sort_order=0,
            )
        ],
    )


async def _make_world(*, solo: bool = False) -> SimpleNamespace:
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

    owner = _user("owner", "owner@harrogatejoinery.test")
    approver = _user("bookkeeper", "bookkeeper@harrogatejoinery.test")
    people = [owner] if solo else [owner, approver]
    entity = _entity(owner.id)
    customer = Contact(
        id=uuid.uuid4(),
        type="customer",
        name="Riverside Cafe",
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
    accounts = [
        _account(entity.id, "1100", "Accounts Receivable", "Asset", "CurrentAsset"),
        _account(entity.id, "4000", "Sales Revenue", "Revenue", "Revenue"),
        _account(entity.id, "2210", "VAT Output", "Liability", "CurrentLiability"),
    ]
    # £1,020: at/above the £500 auto-approval line.
    big = _invoice(customer.id, subtotal=85000, vat_total=17000)
    # £240: below it.
    small = _invoice(customer.id, subtotal=20000, vat_total=4000)

    db.add_all([*people, entity, customer, *accounts, big, small])
    await db.commit()
    for invoice in (big, small):
        await db.refresh(invoice)

    return SimpleNamespace(
        db=db,
        engine=engine,
        factory=factory,
        owner=owner,
        approver=approver,
        entity=entity,
        customer=customer,
        accounts={a.code: a for a in accounts},
        big=big,
        small=small,
    )


@pytest.fixture
async def world():
    w = await _make_world()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


# ---------------------------------------------------------------------------
# Counting helpers — a posting reaches the ledger only through a POSTED
# transaction, so that is what "posted nothing" has to mean.
# ---------------------------------------------------------------------------


async def _posted_posting_count(db: AsyncSession) -> int:
    stmt = (
        select(func.count())
        .select_from(Posting)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(Transaction.status == "posted")
    )
    return (await db.execute(stmt)).scalar_one()


async def _transaction_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(Transaction))).scalar_one()


async def _approval_count(db: AsyncSession) -> int:
    from src.models.approval import ApprovalRequest

    return (
        await db.execute(select(func.count()).select_from(ApprovalRequest))
    ).scalar_one()


# ---------------------------------------------------------------------------
# Preview
# ---------------------------------------------------------------------------


async def test_create_then_preview_balances_through_the_real_create_path(
    world: SimpleNamespace,
) -> None:
    """Create → preview: the created invoice's own totals are what balance.

    ``create_invoice`` floors VAT per line (99999 × 20% = 19999.8 → 19999);
    the preview must post that stored 19999, not a recomputation of anything
    and never a plug leg.
    """
    from src.validators.invoice import InvoiceCreate, InvoiceLineCreate

    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            issue_date=TODAY,
            due_date=TODAY,
            lines=[
                InvoiceLineCreate(
                    description="Consulting",
                    quantity=3,
                    unit_price=33333,
                    vat_rate="20%",
                )
            ],
        ),
    )

    preview = await InvoiceService.preview_invoice(world.db, created.id)

    assert preview["subtotal"] == 99999
    assert preview["vat_total"] == 19999  # floored, not 20000
    assert preview["total"] == 119998
    assert preview["balanced"] is True
    assert [(leg["account_code"], leg["debit_pence"], leg["credit_pence"]) for leg in preview["legs"]] == [
        ("1100", 119998, 0),
        ("4000", 0, 99999),
        ("2210", 0, 19999),
    ]


async def test_preview_shows_ar_revenue_and_output_vat_balanced(
    world: SimpleNamespace,
) -> None:
    """AR Dr gross / Revenue Cr net / VAT Cr vat, and it balances."""
    preview = await InvoiceService.preview_invoice(world.db, world.big.id)

    assert preview["balanced"] is True
    assert preview["subtotal"] == 85000
    assert preview["vat_total"] == 17000
    assert preview["total"] == 102000
    legs = preview["legs"]
    assert [(leg["account_code"], leg["debit_pence"], leg["credit_pence"]) for leg in legs] == [
        ("1100", 102000, 0),
        ("4000", 0, 85000),
        ("2210", 0, 17000),
    ]
    assert [leg["account_name"] for leg in legs] == [
        "Accounts Receivable",
        "Sales Revenue",
        "VAT Output",
    ]
    assert sum(leg["debit_pence"] for leg in legs) == sum(
        leg["credit_pence"] for leg in legs
    )


async def test_preview_omits_vat_leg_when_there_is_no_vat(
    world: SimpleNamespace,
) -> None:
    """A zero-VAT invoice has two legs and still balances."""
    z = _invoice(world.customer.id, subtotal=10000, vat_total=0)
    world.db.add(z)
    await world.db.commit()

    preview = await InvoiceService.preview_invoice(world.db, z.id)

    assert [leg["account_code"] for leg in preview["legs"]] == ["1100", "4000"]
    assert preview["balanced"] is True


async def test_preview_uses_stored_totals_not_recomputed_lines(
    world: SimpleNamespace,
) -> None:
    """The invoice's stored subtotal/vat_total are posted, exactly.

    ``_calculate_vat`` floors VAT per line; recomputing from the lines would
    disagree with the invoice the customer was given, so the stored amounts
    are the source of truth — and this invoice's line deliberately does not
    add up to its stored VAT.
    """
    odd = _invoice(
        world.customer.id, subtotal=85000, vat_total=16999, line_vat=17123
    )
    world.db.add(odd)
    await world.db.commit()

    preview = await InvoiceService.preview_invoice(world.db, odd.id)

    assert preview["vat_total"] == 16999
    assert preview["total"] == 101999
    vat_leg = [leg for leg in preview["legs"] if leg["account_code"] == "2210"][0]
    assert vat_leg["credit_pence"] == 16999
    assert preview["balanced"] is True


async def test_preview_and_approve_use_the_same_builder(
    world: SimpleNamespace, monkeypatch
) -> None:
    """What the preview shows cannot drift from what posts: one builder."""
    calls: list[uuid.UUID] = []
    original = InvoiceService.build_invoice_postings

    async def recording_builder(db, invoice):
        calls.append(invoice.id)
        return await original(db, invoice)

    monkeypatch.setattr(
        InvoiceService, "build_invoice_postings", staticmethod(recording_builder)
    )

    await InvoiceService.preview_invoice(world.db, world.small.id)
    await InvoiceService.approve_invoice(world.db, world.small.id, world.owner.id)

    assert calls == [world.small.id, world.small.id]


async def test_preview_missing_coa_is_the_same_refusal_as_posting(
    world: SimpleNamespace,
) -> None:
    """No 2210 account: the preview refuses exactly like the posting would."""
    from src.services.invoice_service import InvoiceServiceError

    await world.db.delete(
        [a for a in world.accounts.values() if a.code == "2210"][0]
    )
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.preview_invoice(world.db, world.big.id)

    assert exc_info.value.status_code == 422
    assert "2210" in exc_info.value.message


# ---------------------------------------------------------------------------
# Approve below the threshold — posts once, twice is a no-op
# ---------------------------------------------------------------------------


async def test_approve_below_threshold_posts_and_numbers(
    world: SimpleNamespace,
) -> None:
    """£240: posted, invoice still a draft, reference assigned, id recorded."""
    result = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )

    assert result["status"] == "posted"
    assert result["transaction_id"] is not None
    assert result["reference"] == "INV-2026-0001"

    await world.db.refresh(world.small)
    assert world.small.status == "draft"  # approved ≠ sent
    assert world.small.transaction_id == result["transaction_id"]
    assert world.small.reference == "INV-2026-0001"

    tx = await world.db.get(Transaction, result["transaction_id"])
    assert tx.status == "posted"
    assert tx.reference.startswith("JE-2026-")
    assert tx.total_amount == 24000
    assert await _posted_posting_count(world.db) == 3


async def test_second_approve_below_threshold_posts_nothing_new(
    world: SimpleNamespace,
) -> None:
    """The idempotency crux: a second approve must not double post."""
    first = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )
    postings_after_first = await _posted_posting_count(world.db)

    second = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )

    assert second["status"] == "posted"
    assert second["transaction_id"] == first["transaction_id"]
    assert await _posted_posting_count(world.db) == postings_after_first == 3
    assert await _transaction_count(world.db) == 1
    assert await _approval_count(world.db) == 0


# ---------------------------------------------------------------------------
# Approve at/above the threshold — pending, then the retry posts once
# ---------------------------------------------------------------------------


async def test_approve_above_threshold_is_pending_and_posts_nothing(
    world: SimpleNamespace,
) -> None:
    """£1,020: an approval id, a draft journal, and nothing in the ledger."""
    result = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )

    assert result["status"] == "pending_approval"
    assert result["approval_id"] is not None
    assert await _posted_posting_count(world.db) == 0

    await world.db.refresh(world.big)
    assert world.big.status == "draft"
    assert world.big.transaction_id == result["transaction_id"]
    assert world.big.reference == "INV-2026-0001"

    tx = await world.db.get(Transaction, result["transaction_id"])
    assert tx.status == "draft"
    assert await _transaction_count(world.db) == 1
    assert await _approval_count(world.db) == 1


async def test_retry_while_pending_never_creates_a_second_transaction(
    world: SimpleNamespace,
) -> None:
    """Retrying the gate is how the chat flow waits — it must reuse the draft."""
    first = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    second = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )

    assert first["status"] == second["status"] == "pending_approval"
    assert second["transaction_id"] == first["transaction_id"]
    assert second["approval_id"] == first["approval_id"]
    assert await _transaction_count(world.db) == 1
    assert await _approval_count(world.db) == 1
    assert await _posted_posting_count(world.db) == 0
    await world.db.refresh(world.big)
    assert world.big.reference == "INV-2026-0001"  # not renumbered by the retry


async def test_numbering_after_a_rejected_draft_leaves_a_gap_not_a_collision(
    world: SimpleNamespace,
) -> None:
    """Rejecting a middle draft must not hand its number to the next approval.

    Numbering on approval + deleting a rejected draft means the live
    references are no longer contiguous. Allocating by COUNT would then reissue
    a number that is already taken (0002 here) and hit the unique constraint.
    """
    first = _invoice(world.customer.id, subtotal=85000, vat_total=17000)
    second = _invoice(world.customer.id, subtotal=85000, vat_total=17000)
    third = _invoice(world.customer.id, subtotal=85000, vat_total=17000)
    world.db.add_all([first, second, third])
    await world.db.commit()

    r1 = await InvoiceService.approve_invoice(world.db, first.id, world.owner.id)
    r2 = await InvoiceService.approve_invoice(world.db, second.id, world.owner.id)
    assert (r1["reference"], r2["reference"]) == ("INV-2026-0001", "INV-2026-0002")

    await InvoiceService.reject_invoice(world.db, first.id)  # a pending draft

    r3 = await InvoiceService.approve_invoice(world.db, third.id, world.owner.id)
    assert r3["status"] == "pending_approval"
    assert r3["reference"] == "INV-2026-0003"  # 0001 stays a gap, 0002 is taken

    live = (
        await world.db.execute(
            select(Invoice.reference).where(Invoice.reference.isnot(None))
        )
    ).scalars().all()
    assert sorted(live) == ["INV-2026-0002", "INV-2026-0003"]


async def test_approve_after_the_approval_is_granted_posts_exactly_once(
    world: SimpleNamespace,
) -> None:
    """Decide the request, approve again: one transaction, three postings."""
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert pending["status"] == "pending_approval"

    decided = await ApprovalService.approve_step(
        world.db, pending["approval_id"], world.approver.id
    )
    assert decided.status == "approved"

    posted = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )

    assert posted["status"] == "posted"
    assert posted["transaction_id"] == pending["transaction_id"]
    assert await _transaction_count(world.db) == 1
    assert await _posted_posting_count(world.db) == 3
    tx = await world.db.get(Transaction, posted["transaction_id"])
    assert tx.status == "posted"

    # And approving a posted invoice again still posts nothing.
    again = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert again["status"] == "posted"
    assert await _posted_posting_count(world.db) == 3
    assert await _transaction_count(world.db) == 1


# ---------------------------------------------------------------------------
# Send — issues only an approved invoice, and never touches the ledger
# ---------------------------------------------------------------------------


async def test_send_unapproved_invoice_is_422_and_changes_nothing(
    world: SimpleNamespace,
) -> None:
    """No journal yet: 422 ``invoice_not_approved``, no PDF, no status change."""
    from src.models.document import Document

    with pytest.raises(InvoiceNotApprovedError) as exc_info:
        await InvoiceService.send_invoice(world.db, world.small.id)

    exc = exc_info.value
    assert exc.status_code == 422
    assert exc.error_type == "invoice_not_approved"
    assert "Approve the invoice first" in exc.message

    await world.db.refresh(world.small)
    assert world.small.status == "draft"
    assert world.small.reference is None
    assert world.small.sent_at is None
    assert (
        await world.db.execute(select(func.count()).select_from(Document))
    ).scalar_one() == 0


async def test_send_while_the_journal_is_still_a_draft_is_refused(
    world: SimpleNamespace,
) -> None:
    """Pending approval is not approved: send refuses and names the status."""
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert pending["status"] == "pending_approval"

    with pytest.raises(InvoiceNotApprovedError) as exc_info:
        await InvoiceService.send_invoice(world.db, world.big.id)

    assert exc_info.value.transaction_status == "draft"
    await world.db.refresh(world.big)
    assert world.big.status == "draft"


async def test_send_approved_invoice_archives_marks_sent_and_leaves_ledger_alone(
    world: SimpleNamespace,
) -> None:
    """The ledger is untouched by send; the archived copy and ``sent`` appear."""
    from src.models.document import Document

    approved = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )
    postings_at_approval = await _posted_posting_count(world.db)
    assert postings_at_approval == 3

    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        sent = await InvoiceService.send_invoice(world.db, world.small.id)

    assert sent.status == "sent"
    assert sent.sent_at is not None
    assert sent.reference == approved["reference"]  # numbered at approval, not here
    assert sent.pdf_document_id is not None
    assert sent.transaction_id == approved["transaction_id"]
    assert sent.transaction_status == "posted"

    documents = (
        await world.db.execute(
            select(Document).where(Document.invoice_id == world.small.id)
        )
    ).scalars().all()
    assert len(documents) == 1
    assert documents[0].filename == f"invoice-{approved['reference']}.pdf"

    # Send posted nothing: the count is exactly what approval posted.
    assert await _posted_posting_count(world.db) == postings_at_approval == 3
    assert await _transaction_count(world.db) == 1


# ---------------------------------------------------------------------------
# Reject — a draft goes with its journal draft; a posted one never goes
# ---------------------------------------------------------------------------


async def test_reject_a_plain_draft_deletes_the_invoice_and_posts_nothing(
    world: SimpleNamespace,
) -> None:
    """Nothing exists to reverse: the row goes, the ledger was never touched."""
    invoice_id = world.small.id

    await InvoiceService.reject_invoice(world.db, invoice_id)

    assert await world.db.get(Invoice, invoice_id) is None
    assert await _posted_posting_count(world.db) == 0


async def test_reject_a_pending_draft_discards_its_journal_draft(
    world: SimpleNamespace,
) -> None:
    """The transaction draft is deleted with the invoice — no orphan."""
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert pending["status"] == "pending_approval"
    invoice_id = world.big.id

    await InvoiceService.reject_invoice(world.db, invoice_id)

    assert await world.db.get(Invoice, invoice_id) is None
    assert await world.db.get(Transaction, pending["transaction_id"]) is None
    assert await _transaction_count(world.db) == 0
    assert (
        await world.db.execute(select(func.count()).select_from(Posting))
    ).scalar_one() == 0
    assert await _posted_posting_count(world.db) == 0


async def test_reject_a_posted_invoice_is_422_and_deletes_nothing(
    world: SimpleNamespace,
) -> None:
    """A posted journal is append-only: credit note or cancel, never delete."""
    approved = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )
    invoice_id = world.small.id

    with pytest.raises(InvoiceAlreadyPostedError) as exc_info:
        await InvoiceService.reject_invoice(world.db, invoice_id)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invoice_already_posted"
    assert await world.db.get(Invoice, invoice_id) is not None
    assert await world.db.get(Transaction, approved["transaction_id"]) is not None
    assert await _posted_posting_count(world.db) == 3


async def test_reject_a_sent_invoice_is_refused(world: SimpleNamespace) -> None:
    """Only a draft can be rejected."""
    from src.services.invoice_service import InvoiceLifecycleError

    await InvoiceService.approve_invoice(world.db, world.small.id, world.owner.id)
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        await InvoiceService.send_invoice(world.db, world.small.id)

    with pytest.raises(InvoiceLifecycleError) as exc_info:
        await InvoiceService.reject_invoice(world.db, world.small.id)

    assert exc_info.value.status_code == 422
    await world.db.refresh(world.small)
    assert world.small.status == "sent"


# ---------------------------------------------------------------------------
# InvoiceResponse carries the link (the pydantic-kwargs trap)
# ---------------------------------------------------------------------------


async def test_invoice_response_carries_transaction_id_and_status(
    world: SimpleNamespace,
) -> None:
    """The mapper must fill both — pydantic v2 silently drops unknown kwargs."""
    draft = await InvoiceService.get_invoice(world.db, world.small.id)
    assert draft.transaction_id is None
    assert draft.transaction_status is None

    await InvoiceService.approve_invoice(world.db, world.small.id, world.owner.id)

    approved = await InvoiceService.get_invoice(world.db, world.small.id)
    assert approved.transaction_id is not None
    assert approved.transaction_status == "posted"

    listed, total = await InvoiceService.list_invoices(world.db)
    assert total == 2
    by_id = {item.id: item for item in listed}
    assert by_id[world.small.id].transaction_status == "posted"
    assert by_id[world.big.id].transaction_status is None


# ---------------------------------------------------------------------------
# Numbering — MAX+1 reissues the top of the sequence (verifier defect 4)
# ---------------------------------------------------------------------------


async def test_rejecting_the_highest_numbered_draft_reuses_its_number(
    world: SimpleNamespace,
) -> None:
    """MAX+1 is collision-free, but it is NOT gap-preserving at the top.

    Numbering on approval and deleting a rejected draft frees the highest
    number, and MAX(live)+1 hands it out again. That is what the code does —
    the corrected docstring says exactly this — while rejecting a number
    BELOW the highest leaves a gap (pinned by the test above).
    """
    first = _invoice(world.customer.id, subtotal=85000, vat_total=17000)
    second = _invoice(world.customer.id, subtotal=85000, vat_total=17000)
    third = _invoice(world.customer.id, subtotal=85000, vat_total=17000)
    world.db.add_all([first, second, third])
    await world.db.commit()

    r1 = await InvoiceService.approve_invoice(world.db, first.id, world.owner.id)
    r2 = await InvoiceService.approve_invoice(world.db, second.id, world.owner.id)
    assert (r1["reference"], r2["reference"]) == ("INV-2026-0001", "INV-2026-0002")

    await InvoiceService.reject_invoice(world.db, second.id)  # the highest

    r3 = await InvoiceService.approve_invoice(world.db, third.id, world.owner.id)
    assert r3["reference"] == "INV-2026-0002"  # reused, not 0003
    assert r3["reference"] != r1["reference"]  # and never 0001


# ---------------------------------------------------------------------------
# Cancel — an approved invoice reverses; a pending one discards its draft
# (verifier defect 1)
# ---------------------------------------------------------------------------


async def test_cancel_an_approved_but_unsent_invoice_reverses_and_cancels(
    world: SimpleNamespace,
) -> None:
    """A draft invoice whose journal is posted must not orphan the posting.

    Before the fix, cancel only checked ``status == 'draft'`` and left the
    three posted postings live, after which both a credit note (needs
    sent/viewed/paid) and a reject (journal posted) refused: a dead end.
    """
    approved = await InvoiceService.approve_invoice(
        world.db, world.small.id, world.owner.id
    )
    original = await world.db.get(Transaction, approved["transaction_id"])
    assert original.status == "posted"
    original_postings = (
        await world.db.execute(
            select(Posting).where(Posting.transaction_id == original.id)
        )
    ).scalars().all()
    assert len(original_postings) == 3

    cancelled = await InvoiceService.cancel_invoice(world.db, world.small.id)

    assert cancelled.status == "cancelled"
    await world.db.refresh(world.small)
    assert world.small.status == "cancelled"
    # The original journal is append-only: still posted, never deleted, and
    # the invoice still points at it.
    await world.db.refresh(original)
    assert original.status == "posted"
    assert world.small.transaction_id == original.id

    others = (
        await world.db.execute(
            select(Transaction).where(Transaction.id != original.id)
        )
    ).scalars().all()
    assert len(others) == 1
    reversal = others[0]
    assert reversal.status == "posted"
    assert reversal.description == (
        "Reversal of INV-2026-0001 (invoice cancelled)"
    )
    assert reversal.effective_date == date.today()
    assert reversal.total_amount == 24000
    assert reversal.reference.startswith("JE-2026-")

    legs = (
        await world.db.execute(
            select(Posting).where(Posting.transaction_id == reversal.id)
        )
    ).scalars().all()
    assert len(legs) == 3
    by_account = {p.account_id: p for p in legs}
    ar = by_account[world.accounts["1100"].id]
    assert (ar.debit_amount, ar.credit_amount) == (0, 24000)
    revenue = by_account[world.accounts["4000"].id]
    assert (revenue.debit_amount, revenue.credit_amount) == (20000, 0)
    vat = by_account[world.accounts["2210"].id]
    assert (vat.debit_amount, vat.credit_amount) == (4000, 0)
    # Every account nets to zero across the original and its mirror.
    net: dict[uuid.UUID, int] = {}
    for posting in [*original_postings, *legs]:
        net[posting.account_id] = net.get(posting.account_id, 0) + (
            posting.debit_amount - posting.credit_amount
        )
    assert net and all(value == 0 for value in net.values())
    # 3 original + 3 reversal postings, all under POSTED journals.
    assert await _posted_posting_count(world.db) == 6


async def test_cancel_a_pending_invoice_discards_its_journal_draft(
    world: SimpleNamespace,
) -> None:
    """Approved but awaiting a second approver: nothing posted, so discard it."""
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert pending["status"] == "pending_approval"
    tx_id = pending["transaction_id"]

    cancelled = await InvoiceService.cancel_invoice(world.db, world.big.id)

    assert cancelled.status == "cancelled"
    assert cancelled.transaction_id is None
    await world.db.refresh(world.big)
    assert world.big.status == "cancelled"
    assert world.big.transaction_id is None
    assert await world.db.get(Transaction, tx_id) is None
    assert await _transaction_count(world.db) == 0
    assert (
        await world.db.execute(select(func.count()).select_from(Posting))
    ).scalar_one() == 0
    assert await _posted_posting_count(world.db) == 0


async def test_cancel_a_plain_draft_is_unchanged(world: SimpleNamespace) -> None:
    """No journal at all: exactly the old Draft → Cancelled behaviour."""
    assert world.small.transaction_id is None

    cancelled = await InvoiceService.cancel_invoice(world.db, world.small.id)

    assert cancelled.status == "cancelled"
    assert cancelled.transaction_id is None
    assert await _transaction_count(world.db) == 0
    assert await _posted_posting_count(world.db) == 0


# ---------------------------------------------------------------------------
# The chat cannot reach an invoice journal (verifier defect 2)
# ---------------------------------------------------------------------------


async def _ordinary_draft(world: SimpleNamespace) -> Transaction:
    """A plain draft with no invoice behind it — the chat's normal case."""
    ordinary = Transaction(
        id=uuid.uuid4(),
        entity_id=world.entity.id,
        reference=None,
        description="Coffee and milk",
        status="draft",
        effective_date=TODAY,
        idempotency_key=uuid.uuid4(),
        total_amount=0,
        currency="GBP",
        created_at=NOW,
        updated_at=NOW,
    )
    world.db.add(ordinary)
    await world.db.commit()
    return ordinary


async def test_discard_an_invoice_journal_is_422_and_deletes_nothing(
    world: SimpleNamespace,
) -> None:
    """The generic draft discard refuses a journal an invoice owns.

    On PostgreSQL the FK RESTRICT would 500; where SQLite FKs are off the
    invoice would keep a dangling ``transaction_id``. The typed 422 comes
    before either.
    """
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    tx_id = pending["transaction_id"]

    with pytest.raises(TransactionOwnedByInvoiceError) as exc_info:
        await TransactionService.discard_draft(world.db, tx_id)

    exc = exc_info.value
    assert exc.status_code == 422
    assert exc.error_type == "transaction_owned_by_invoice"
    assert str(world.big.id) in exc.message
    assert "invoice" in exc.message
    assert await world.db.get(Transaction, tx_id) is not None
    await world.db.refresh(world.big)
    assert world.big.transaction_id == tx_id
    assert (
        await world.db.execute(select(func.count()).select_from(Posting))
    ).scalar_one() == 3


async def test_pending_listing_excludes_an_invoice_journal(
    world: SimpleNamespace,
) -> None:
    """The pending list never offers an invoice journal to the chat."""
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert pending["status"] == "pending_approval"
    ordinary = await _ordinary_draft(world)

    drafts, total = await TransactionService.list_transactions(
        world.db, status="draft", exclude_invoice_linked=True
    )
    assert total == 1
    assert [t.id for t in drafts] == [ordinary.id]
    assert pending["transaction_id"] not in {t.id for t in drafts}

    # Unfiltered, the invoice journal IS a draft and would be offered —
    # exactly the exposure the flag removes.
    everything, everything_total = await TransactionService.list_transactions(
        world.db, status="draft"
    )
    assert everything_total == 2
    assert pending["transaction_id"] in {t.id for t in everything}


async def test_discarding_an_ordinary_draft_still_works(
    world: SimpleNamespace,
) -> None:
    """The refusal is specific to invoice journals, not to drafts in general."""
    ordinary = await _ordinary_draft(world)

    await TransactionService.discard_draft(world.db, ordinary.id)

    assert await world.db.get(Transaction, ordinary.id) is None


# ---------------------------------------------------------------------------
# Reject error order — lifecycle before "already posted" (verifier defect 3)
# ---------------------------------------------------------------------------


async def test_reject_error_order_sent_is_lifecycle_and_draft_is_already_posted(
    world: SimpleNamespace,
) -> None:
    """A sent invoice is refused as a lifecycle error, not as "posted".

    Order matters: the status check runs first, so a sent invoice (whose
    journal is always posted) gets ``InvoiceLifecycleError``; the typed
    ``invoice_already_posted`` is reserved for the approved-but-unsent draft
    whose status still says draft. Both are 422.
    """
    from src.services.invoice_service import InvoiceLifecycleError

    await InvoiceService.approve_invoice(world.db, world.small.id, world.owner.id)
    with pytest.raises(InvoiceAlreadyPostedError) as draft_exc:
        await InvoiceService.reject_invoice(world.db, world.small.id)
    assert type(draft_exc.value) is InvoiceAlreadyPostedError
    assert draft_exc.value.status_code == 422
    assert draft_exc.value.error_type == "invoice_already_posted"

    # Big is above the threshold: grant the request, approve again to post,
    # then send, so the invoice is 'sent' with a posted journal.
    pending = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert pending["status"] == "pending_approval"
    await ApprovalService.approve_step(
        world.db, pending["approval_id"], world.approver.id
    )
    posted = await InvoiceService.approve_invoice(
        world.db, world.big.id, world.owner.id
    )
    assert posted["status"] == "posted"
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        await InvoiceService.send_invoice(world.db, world.big.id)

    with pytest.raises(InvoiceLifecycleError) as sent_exc:
        await InvoiceService.reject_invoice(world.db, world.big.id)
    assert type(sent_exc.value) is InvoiceLifecycleError
    assert sent_exc.value.status_code == 422
    assert "sent" in sent_exc.value.message
    await world.db.refresh(world.big)
    assert world.big.status == "sent"



# ---------------------------------------------------------------------------
# Solo account: one user, one possible decision — and it must not be asked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_solo_account_posts_without_inventing_a_second_approver() -> None:
    """One user, one possible decision: record it, do not leave it pending.

    The live symptom this covers: a single-user book was challenged for a
    second approver on a £1,020 invoice and could never satisfy it, because
    the solo request was created pending and nothing ever decided it. The
    account cannot produce a second signature, so the honest answer is to
    record the requester's own decision (`solo_approver`) and let the entry
    post.
    """
    from src.models.approval import ApprovalRequest, ApprovalStep
    from src.services.invoice_service import InvoiceService

    world = await _make_world(solo=True)
    try:
        outcome = await InvoiceService.approve_invoice(
            world.db, world.big.id, world.owner.id
        )

        assert outcome["status"] == "posted"
        assert outcome["reference"] == "INV-2026-0001"

        requests = (
            await world.db.execute(select(ApprovalRequest))
        ).scalars().all()
        assert len(requests) == 1
        request = requests[0]
        # Decided, not left open — and honest about what it was.
        assert request.status == "approved"
        assert request.solo_approver is True
        assert request.total_levels == 1

        steps = (
            await world.db.execute(
                select(ApprovalStep).where(
                    ApprovalStep.approval_request_id == request.id
                )
            )
        ).scalars().all()
        assert len(steps) == 1
        assert steps[0].status == "approved"
        assert steps[0].approver_id == world.owner.id
        assert "Self-authorised" in (steps[0].comment or "")
    finally:
        await world.db.close()
        await world.engine.dispose()


@pytest.mark.asyncio
async def test_a_below_threshold_invoice_asks_nothing_at_all() -> None:
    """Under the line the gate returns before a request exists — on any account.

    This is why the solo fix must live where the request IS created: below
    £500 there is no request to decide, and above it a solo account used to
    get one that nothing could ever approve.
    """
    from src.models.approval import ApprovalRequest
    from src.services.invoice_service import InvoiceService

    world = await _make_world(solo=True)
    try:
        outcome = await InvoiceService.approve_invoice(
            world.db, world.small.id, world.owner.id
        )
        assert outcome["status"] == "posted"

        requests = (
            await world.db.execute(select(ApprovalRequest))
        ).scalars().all()
        assert requests == []
    finally:
        await world.db.close()
        await world.engine.dispose()


@pytest.mark.asyncio
async def test_two_users_still_get_a_real_request_to_decide() -> None:
    """The solo shortcut must not weaken a book that has another approver."""
    from src.models.approval import ApprovalRequest
    from src.services.invoice_service import InvoiceService

    world = await _make_world()  # owner + bookkeeper
    try:
        outcome = await InvoiceService.approve_invoice(
            world.db, world.big.id, world.owner.id
        )

        assert outcome["status"] == "pending_approval"
        assert outcome["levels"] == 1
        assert outcome["solo_approver"] is False

        request = (
            await world.db.execute(select(ApprovalRequest))
        ).scalars().one()
        assert request.status == "pending"
        assert request.solo_approver is False
    finally:
        await world.db.close()
        await world.engine.dispose()


@pytest.mark.asyncio
async def test_a_role_that_may_not_approve_cannot_self_approve_by_being_alone() -> None:
    """One user is not one *approver*: a viewer must not gain the power.

    The solo shortcut exists because the account cannot produce a second
    signature — not to hand a role that may never approve the right to do so
    by having nobody else in the book. The request stays pending, the same
    wall approve_step puts up.
    """
    from src.models.approval import ApprovalRequest
    from src.models.user import User
    from src.services.invoice_service import InvoiceService

    world = await _make_world(solo=True)
    try:
        viewer = await world.db.get(User, world.owner.id)
        viewer.role = "viewer"
        await world.db.commit()

        outcome = await InvoiceService.approve_invoice(
            world.db, world.big.id, world.owner.id
        )

        assert outcome["status"] == "pending_approval"
        request = (
            await world.db.execute(select(ApprovalRequest))
        ).scalars().one()
        assert request.status == "pending"
        # Nothing reached the ledger.
        from src.models.transaction import Transaction

        posted = (
            await world.db.execute(
                select(Transaction).where(Transaction.status == "posted")
            )
        ).scalars().all()
        assert posted == []
    finally:
        await world.db.close()
        await world.engine.dispose()
