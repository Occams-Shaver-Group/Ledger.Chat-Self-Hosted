"""F52 + F53 — the invoice prints its real seller and keeps the sent copy.

F52: the seller block used to fall back to hardcoded literals ("Agentic
Accounting Ltd / 71-75 Shelton Street") because ``generate_pdf`` passed no
seller to the template. The seller is now the entity, resolved by the same
helper the GL posting uses; an incomplete identity is a 422, never a literal.

F53: sending renders the PDF once and stores it, linked to the invoice, in the
same transaction as the reference and the ``sent`` status. The download serves
that archived copy, so editing the address cannot change a document that was
already sent.

These tests run against a real in-memory SQLite session (hand-written DDL, the
codebase's established pattern for PostgreSQL-specific types). WeasyPrint
cannot run on this machine (its native libraries are missing), so the
HTML → PDF writer is patched with a minimal but genuinely valid PDF; everything
up to and including the HTML is exercised for real.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config.database import get_db
from src.index import app
from src.models.contact import Contact
from src.models.document import Document
from src.models.entity import Entity
from src.models.invoice import Invoice, InvoiceLine
from src.models.transaction import Transaction
from src.services.invoice_service import InvoiceService, SellerIdentityError

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
TODAY = date(2026, 11, 28)

# ---------------------------------------------------------------------------
# SQLite schema — only the tables these paths touch
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA = [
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
        ledger_name VARCHAR(64) NOT NULL,
        setup_state VARCHAR(16) NOT NULL DEFAULT 'none',
        created_by CHAR(36) NOT NULL,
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
    CREATE TABLE IF NOT EXISTS transactions (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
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
]


# ---------------------------------------------------------------------------
# A minimal, genuinely valid PDF (used in place of WeasyPrint)
# ---------------------------------------------------------------------------


def _minimal_pdf(text_line: str) -> bytes:
    """One-page PDF carrying ``text_line`` as visible Helvetica text.

    Valid enough to open in a viewer: header, catalog/pages/page/font,
    a content stream, an xref table and ``%%EOF``.
    """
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


def _entity(**overrides) -> Entity:
    values = {
        "id": uuid.uuid4(),
        "name": "Harrogate Joinery Ltd",
        "legal_type": "limited_company",
        "framework": "uk-gaap",
        "fiscal_year_start": "04-06",
        "vat_registered": True,
        "vat_number": "GB123456789",
        "vat_scheme": "standard",
        "address_line1": "12 High Street",
        "address_line2": "Unit 4",
        "city": "Harrogate",
        "postcode": "HG1 1AA",
        "country": "United Kingdom",
        "company_number": "01234567",
        "email": "hello@harrogatejoinery.test",
        "phone": "01423 000000",
        "currency": "GBP",
        "ledger_name": f"entity-{uuid.uuid4().hex[:8]}",
        "setup_state": "complete",
        "created_by": uuid.uuid4(),
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return Entity(**values)


def _contact(**overrides) -> Contact:
    values = {
        "id": uuid.uuid4(),
        "type": "customer",
        "name": "Riverside Cafe",
        "company": None,
        "email": None,
        "phone": None,
        "address_line1": "1 Mill Lane",
        "address_line2": None,
        "city": "Leeds",
        "postcode": "LS1 1AA",
        "country": "GB",
        "vat_number": None,
        "payment_terms": "Net 30",
        "default_gl_account_id": None,
        "currency": "GBP",
        "status": "active",
        "total_invoiced": 0,
        "total_paid": 0,
        "total_owing": 0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return Contact(**values)


async def _make_world(**entity_overrides) -> SimpleNamespace:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    db = factory()

    entity = _entity(**entity_overrides)
    contact = _contact()
    invoice_id = uuid.uuid4()
    invoice = Invoice(
        id=invoice_id,
        reference=None,
        contact_id=contact.id,
        status="draft",
        issue_date=TODAY,
        due_date=TODAY,
        subtotal=85000,
        vat_total=17000,
        total=102000,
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
                unit_price=85000,
                vat_rate="20%",
                vat_amount=17000,
                line_total=102000,
                sort_order=0,
            )
        ],
    )
    db.add_all([entity, contact, invoice])
    await db.commit()
    # Load the computed pdf_document_id now: an unloaded column_property
    # lazily emits SQL, which async sessions refuse outside a greenlet.
    await db.refresh(invoice)

    return SimpleNamespace(db=db, engine=engine, factory=factory, entity=entity,
                           contact=contact, invoice=invoice)


async def _count_documents(db: AsyncSession, invoice_id: uuid.UUID | None = None) -> int:
    stmt = select(func.count()).select_from(Document)
    if invoice_id is not None:
        stmt = stmt.where(Document.invoice_id == invoice_id)
    return (await db.execute(stmt)).scalar_one()


async def _approve(
    world: SimpleNamespace,
    reference: str = "INV-2026-0001",
) -> Transaction:
    """Stand in for F55 approval: link a POSTED journal and number the invoice.

    Approval itself — numbering on approval, the £500 gate, posting through
    ``ensure_approved`` — is exercised against the real gate in
    ``test_invoice_approval_flow.py``. These F53 tests only need the state it
    leaves behind (a numbered invoice with a posted journal), because
    ``send_invoice`` now requires exactly that and never posts or numbers.
    """
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=world.entity.id,
        reference="JE-2026-0001",
        description=f"Invoice {reference}",
        contact_id=world.contact.id,
        document_reference=None,
        counterparty_required=False,
        total_amount=world.invoice.total,
        currency="GBP",
        status="posted",
        effective_date=TODAY,
        idempotency_key=uuid.uuid4(),
        recorded_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    world.db.add(tx)
    world.invoice.reference = reference
    world.invoice.transaction_id = tx.id
    await world.db.commit()
    return tx


@pytest.fixture
async def world():
    w = await _make_world()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


# ---------------------------------------------------------------------------
# F52 — the seller block
# ---------------------------------------------------------------------------


async def test_rendered_html_names_the_real_seller(world: SimpleNamespace) -> None:
    """The entity's own name, address and VAT number are printed."""
    html = await InvoiceService.render_invoice_html(world.db, world.invoice)

    assert "Harrogate Joinery Ltd" in html
    assert "12 High Street" in html
    assert "Unit 4" in html
    assert "Harrogate" in html
    assert "HG1 1AA" in html
    assert "United Kingdom" in html
    assert "GB123456789" in html
    assert "Company No: 01234567" in html
    assert "hello@harrogatejoinery.test" in html
    assert "01423 000000" in html
    # The defect itself: no hardcoded company block anywhere.
    assert "Shelton Street" not in html
    assert "WC2H 9JQ" not in html
    assert "Agentic Accounting Ltd" not in html


async def test_two_entities_produce_two_different_seller_blocks(
    world: SimpleNamespace,
) -> None:
    """The seller follows the entity, not a literal."""
    first = await InvoiceService.render_invoice_html(world.db, world.invoice)

    world.entity.is_active = False
    other = _entity(
        name="Whitby Boat Works Ltd",
        address_line1="7 Harbour Road",
        city="Whitby",
        postcode="YO21 1AA",
        vat_number="GB987654321",
    )
    world.db.add(other)
    await world.db.commit()

    second = await InvoiceService.render_invoice_html(world.db, world.invoice)

    assert "Harrogate Joinery Ltd" in first
    assert "Whitby Boat Works Ltd" not in first
    assert "Whitby Boat Works Ltd" in second
    assert "Harrogate Joinery Ltd" not in second
    assert "7 Harbour Road" in second


async def test_two_active_entities_refuse_and_say_why(world: SimpleNamespace) -> None:
    """>1 active entity: no seller can be chosen — 422 naming the reason."""
    world.db.add(_entity(name="Whitby Boat Works Ltd"))
    await world.db.commit()

    with pytest.raises(SellerIdentityError) as exc_info:
        await InvoiceService.render_invoice_html(world.db, world.invoice)

    exc = exc_info.value
    assert exc.status_code == 422
    assert exc.error_type == "seller_identity_incomplete"
    assert "2 active entities" in exc.message
    assert "seller identity cannot be determined" in exc.message


async def test_no_active_entity_refuses(world: SimpleNamespace) -> None:
    """No entity: no company to name — 422, never a literal."""
    world.entity.is_active = False
    await world.db.commit()

    with pytest.raises(SellerIdentityError) as exc_info:
        await InvoiceService.render_invoice_html(world.db, world.invoice)

    assert exc_info.value.status_code == 422
    assert "no active entity" in exc_info.value.message


async def test_missing_address_fields_are_named(world: SimpleNamespace) -> None:
    """address_line1 / city / postcode are required and are listed."""
    world.entity.address_line1 = None
    world.entity.city = None
    world.entity.postcode = None
    await world.db.commit()

    with pytest.raises(SellerIdentityError) as exc_info:
        await InvoiceService.render_invoice_html(world.db, world.invoice)

    exc = exc_info.value
    assert exc.status_code == 422
    assert exc.missing_fields == ["address_line1", "city", "postcode"]
    for field in ("address_line1", "city", "postcode"):
        assert field in exc.message


async def test_vat_registered_without_vat_number_is_refused(
    world: SimpleNamespace,
) -> None:
    """A VAT invoice must show the seller's VAT number."""
    world.entity.vat_number = None
    await world.db.commit()

    with pytest.raises(SellerIdentityError) as exc_info:
        await InvoiceService.render_invoice_html(world.db, world.invoice)

    assert exc_info.value.status_code == 422
    assert exc_info.value.missing_fields == ["vat_number"]
    assert "vat_number" in exc_info.value.message


async def test_unregistered_seller_needs_no_vat_number(world: SimpleNamespace) -> None:
    """Not VAT-registered: allowed, and no VAT line is printed."""
    world.entity.vat_registered = False
    world.entity.vat_number = None
    await world.db.commit()

    html = await InvoiceService.render_invoice_html(world.db, world.invoice)

    assert "Harrogate Joinery Ltd" in html
    assert "VAT:" not in html


# ---------------------------------------------------------------------------
# F53 — the archived copy
# ---------------------------------------------------------------------------


async def test_send_archives_exactly_one_pdf_document(world: SimpleNamespace) -> None:
    """Send stores one application/pdf row, with digest, linked to the invoice."""
    await _approve(world)
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        sent = await InvoiceService.send_invoice(world.db, world.invoice.id)

    assert sent.status == "sent"
    assert sent.reference is not None
    assert sent.reference.startswith("INV-2026-")
    assert sent.pdf_document_id is not None

    documents = (
        await world.db.execute(
            select(Document).where(Document.invoice_id == world.invoice.id)
        )
    ).scalars().all()
    assert len(documents) == 1
    document = documents[0]

    assert document.id == sent.pdf_document_id
    assert document.filename == f"invoice-{sent.reference}.pdf"
    assert document.content_type == "application/pdf"
    assert document.content_sha256 == hashlib.sha256(document.content).hexdigest()
    assert document.content.startswith(b"%PDF-")
    assert document.content.rstrip().endswith(b"%%EOF")
    # This world's invoice has entity_id NULL (the legacy/global book), so the
    # archived copy is NULL too — the global book's own scope, per P9. It is
    # never guessed onto the single active entity: a document's entity is a
    # fact about its invoice, not an inference.
    assert document.entity_id is None

    # The document that was sent carries the invoice reference. WeasyPrint is
    # not available here, so the reference is asserted in the rendered HTML
    # (which is what the PDF writer received) and against the archived bytes.
    html = await InvoiceService.render_invoice_html(world.db, world.invoice)
    assert sent.reference in html
    assert sent.reference.encode() in document.content
    assert await _count_documents(world.db) == 1


async def test_send_archives_under_the_invoices_entity(world: SimpleNamespace) -> None:
    """P9: the sent copy is attributed to the invoice's own company.

    ``store_document`` is called by ``send_invoice`` without an ``entity_id``
    argument (that path is invoice logic and out of this slice), so the
    service derives it from the linked invoice row. An invoice that names an
    entity therefore produces a document that names the same one — the fact
    the archive is supposed to preserve.
    """
    world.invoice.entity_id = world.entity.id
    await world.db.commit()
    await _approve(world)

    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        await InvoiceService.send_invoice(world.db, world.invoice.id)

    document = (
        await world.db.execute(
            select(Document).where(Document.invoice_id == world.invoice.id)
        )
    ).scalar_one()
    assert document.entity_id == world.entity.id


async def test_second_fetch_is_byte_identical_after_address_edit(
    world: SimpleNamespace,
) -> None:
    """The archived copy wins: editing the entity cannot change a sent PDF."""
    await _approve(world)
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        await InvoiceService.send_invoice(world.db, world.invoice.id)

    first, first_source = await InvoiceService.get_invoice_pdf(
        world.db, world.invoice.id
    )
    assert first_source == "archived"

    world.entity.address_line1 = "99 New Road"
    world.entity.city = "York"
    await world.db.commit()

    second, second_source = await InvoiceService.get_invoice_pdf(
        world.db, world.invoice.id
    )
    assert second_source == "archived"
    assert second == first

    # Proof the live render DID change — the archive is what keeps it stable.
    html_now = await InvoiceService.render_invoice_html(world.db, world.invoice)
    assert "99 New Road" in html_now
    assert "12 High Street" not in html_now


async def test_draft_renders_on_demand_and_stores_nothing(
    world: SimpleNamespace,
) -> None:
    """A never-sent draft is rendered per request; no document row is made."""
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        pdf_bytes, source = await InvoiceService.get_invoice_pdf(
            world.db, world.invoice.id
        )

    assert source == "rendered"
    assert pdf_bytes.startswith(b"%PDF-")
    assert await _count_documents(world.db) == 0
    assert world.invoice.reference is None
    assert world.invoice.status == "draft"
    assert world.invoice.pdf_document_id is None


async def test_failed_render_leaves_no_sent_status_reference_or_document(
    world: SimpleNamespace,
) -> None:
    """One transaction: a render failure sends nothing at all."""
    invoice_id = world.invoice.id  # read before the rollback expires it
    approved = await _approve(world)
    approved_id = approved.id  # read before the rollback expires it
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=RuntimeError("pdf engine exploded"),
    ):
        with pytest.raises(RuntimeError, match="pdf engine exploded"):
            await InvoiceService.send_invoice(world.db, invoice_id)

    reloaded = await world.db.get(Invoice, invoice_id)
    assert reloaded.status == "draft"
    # The reference and the journal came from approval and are untouched by
    # the failed send — send neither numbers nor posts (F55).
    assert reloaded.reference == "INV-2026-0001"
    assert reloaded.sent_at is None
    assert reloaded.transaction_id == approved_id
    assert await _count_documents(world.db) == 0


async def test_send_refuses_incomplete_seller_and_sends_nothing(
    world: SimpleNamespace,
) -> None:
    """A send the seller block cannot print is refused before any write."""
    invoice_id = world.invoice.id  # read before the rollback expires it
    await _approve(world)
    world.entity.postcode = None
    await world.db.commit()

    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        with pytest.raises(SellerIdentityError) as exc_info:
            await InvoiceService.send_invoice(world.db, invoice_id)

    assert exc_info.value.status_code == 422
    assert exc_info.value.missing_fields == ["postcode"]

    reloaded = await world.db.get(Invoice, invoice_id)
    assert reloaded.status == "draft"
    assert reloaded.reference == "INV-2026-0001"
    assert await _count_documents(world.db) == 0


async def test_store_document_default_still_commits_for_f47_callers() -> None:
    """The F47 callers keep the old commit-inside behaviour by default.

    Attribution is now mandatory (P9), so the caller names its entity — the
    behaviour under test is still the commit boundary, not the scope.
    """
    world = await _make_world()
    try:
        from src.services.document_service import DocumentService

        stored = await DocumentService.store_document(
            world.db,
            b"%PDF-1.4 f47",
            "bill.pdf",
            "application/pdf",
            entity_id=world.entity.id,
        )
        # store_document committed: another session already sees the row.
        async with world.factory() as observer:
            count = (
                await observer.execute(select(func.count()).select_from(Document))
            ).scalar_one()
        assert count == 1
        assert stored.content_sha256 is not None
        assert stored.invoice_id is None
        assert stored.entity_id == world.entity.id
    finally:
        await world.db.close()
        await world.engine.dispose()


# ---------------------------------------------------------------------------
# The route (real DB, real header)
# ---------------------------------------------------------------------------


async def test_pdf_route_reports_rendered_for_a_draft(world: SimpleNamespace) -> None:
    """A never-sent draft renders on demand and says so in the header."""
    invoice_id = world.invoice.id
    app.dependency_overrides[get_db] = lambda: world.db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            with patch(
                "src.services.invoice_service.render_pdf_bytes",
                side_effect=_pdf_for_html,
            ):
                response = await client.get(f"/api/v1/invoices/{invoice_id}/pdf")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["X-Invoice-PDF-Source"] == "rendered"
    assert response.content.startswith(b"%PDF-")
    assert await _count_documents(world.db) == 0


async def test_pdf_route_serves_the_archived_copy_after_send(
    world: SimpleNamespace,
) -> None:
    """After send the route serves the stored bytes and says ``archived``."""
    invoice_id = world.invoice.id
    await _approve(world)
    with patch(
        "src.services.invoice_service.render_pdf_bytes",
        side_effect=_pdf_for_html,
    ):
        sent = await InvoiceService.send_invoice(world.db, invoice_id)

    app.dependency_overrides[get_db] = lambda: world.db
    try:
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/api/v1/invoices/{invoice_id}/pdf")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    assert response.headers["X-Invoice-PDF-Source"] == "archived"
    assert f"invoice-{sent.reference}.pdf" in response.headers["content-disposition"]
    assert response.content.startswith(b"%PDF-")
    assert sent.reference.encode() in response.content


async def test_sent_invoice_without_archive_is_refused_not_re_rendered(
    world: SimpleNamespace,
) -> None:
    """A sent invoice from before F53 has no sent copy to reproduce."""
    from src.services.invoice_service import InvoiceServiceError

    world.invoice.status = "sent"
    world.invoice.reference = "INV-2026-0099"
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.get_invoice_pdf(world.db, world.invoice.id)

    exc = exc_info.value
    assert exc.status_code == 409
    assert exc.error_type == "invoice_pdf_not_archived"
    assert await _count_documents(world.db) == 0


async def test_optional_seller_lines_are_omitted_when_absent(
    world: SimpleNamespace,
) -> None:
    """Only the required block is printed; no empty labels."""
    world.entity.address_line2 = None
    world.entity.company_number = None
    world.entity.email = None
    world.entity.phone = None
    await world.db.commit()

    html = await InvoiceService.render_invoice_html(world.db, world.invoice)

    assert "Company No:" not in html
    assert "hello@harrogatejoinery.test" not in html
    assert "01423 000000" not in html
    assert "Harrogate Joinery Ltd" in html


async def test_restoring_the_same_bytes_never_steals_an_existing_link() -> None:
    """Content addressing dedupes the blob, not the reference.

    The bytes are stored once, so a second store of the same PDF finds the
    first row. Re-pointing it would move that document away from the invoice
    (or transaction) that owns it — and blank the other side's
    pdf_document_id. A link, once set, is only ever filled, never stolen.
    """
    world = await _make_world()
    try:
        from src.services.document_service import DocumentService

        owned = await DocumentService.store_document(
            world.db,
            b"%PDF-1.4 shared",
            "one.pdf",
            "application/pdf",
            invoice_id=world.invoice.id,
            entity_id=world.entity.id,
        )

        # A different owner asks for the same bytes: the link is NOT stolen.
        await DocumentService.store_document(
            world.db,
            b"%PDF-1.4 shared",
            "one.pdf",
            "application/pdf",
            transaction_id=uuid.uuid4(),
            entity_id=world.entity.id,
        )
        await DocumentService.store_document(
            world.db,
            b"%PDF-1.4 shared",
            "one.pdf",
            "application/pdf",
            invoice_id=uuid.uuid4(),
            entity_id=world.entity.id,
        )
        await world.db.refresh(owned)
        assert owned.invoice_id == world.invoice.id
        assert owned.transaction_id is None
    finally:
        await world.db.close()
        await world.engine.dispose()


async def test_amounts_print_with_a_thousands_separator(world: SimpleNamespace) -> None:
    """£12500.00 is a figure a customer misreads; invoices print £12,500.00."""
    from src.services.invoice_service import InvoiceService

    world.invoice.subtotal = 1_000_000
    world.invoice.vat_total = 250_000
    world.invoice.total = 1_250_000
    for line in world.invoice.lines:
        line.unit_price = 500_000
        line.quantity = 2
        line.vat_amount = 250_000
        line.line_total = 1_250_000

    html = await InvoiceService.render_invoice_html(world.db, world.invoice)
    # F63-5: the symbol is the invoice's own currency, so the template now
    # prints the character (Jinja does not autoescape; the old literal was
    # the HTML entity). The thousands separator is what this test pins.
    assert "£12,500.00" in html
    assert "£12500.00" not in html
