"""F64-2a — the e-invoice against a REAL Postgres (deployed schema + 039).

Skipped unless ``CASH_BASIS_TEST_DATABASE_URL`` names a scratch database. The
database must be a schema-only clone of the live schema with migration 039
applied (``alembic upgrade head``); the fixture refuses one holding entities.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from xml.etree import ElementTree as ET

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

URL = os.environ.get("CASH_BASIS_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="CASH_BASIS_TEST_DATABASE_URL is not set (needs a scratch Postgres)",
)

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)

# Child tables first: documents and invoice_lines reference invoices.
_TABLES = (
    "documents",
    "invoice_lines",
    "credit_notes",
    "postings",
    "invoices",
    "transactions",
    "accounts",
    "contacts",
    "entities",
    "users",
)


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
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


async def _seed(db, *, buyer_reference="PO-778"):
    from src.models.account import Account
    from src.models.contact import Contact
    from src.models.entity import Entity
    from src.models.invoice import Invoice, InvoiceLine
    from src.models.transaction import Posting, Transaction
    from src.models.user import User

    user = User(
        id=uuid.uuid4(),
        email="owner@blueharbour.example",
        hashed_password="x",
        display_name="Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name="Blue Harbour Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        vat_number="GB123456789",
        company_number="01234567",
        address_line1="1 Harbour Road",
        city="Bristol",
        postcode="BS1 4AA",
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
    await db.flush()

    def account(code, name, category, type_):
        row = Account(
            id=uuid.uuid4(), entity_id=entity.id, code=code, name=name,
            category=category, type=type_, is_active=True,
        )
        db.add(row)
        return row

    ar = account("1100", "Trade Debtors", "Asset", "CurrentAsset")
    vat = account("2210", "Output VAT", "Liability", "CurrentLiability")
    revenue = account("4000", "Sales", "Revenue", "Revenue")
    account("1010", "Bank Current Account", "Asset", "Bank")
    account("2000", "Trade Creditors", "Liability", "CurrentLiability")
    account("2220", "Input VAT", "Liability", "CurrentLiability")
    account("5000", "Office Costs", "Expense", "Expense")

    contact = Contact(
        id=uuid.uuid4(),
        type="customer",
        name="Northwind Traders",
        email="ap@northwind.example",
        address_line1="2 Market Street",
        city="Leeds",
        postcode="LS1 2AB",
        country="GB",
        vat_number="GB987654321",
        payment_terms="Net 30",
        currency="GBP",
    )
    db.add(contact)
    await db.flush()

    lines = [
        dict(description="Consulting", quantity=2, unit_price=50_000,
             vat_rate="20%", vat_rate_bp=2000, vat_amount=20_000,
             line_total=120_000),
        dict(description="Zero-rated book", quantity=1, unit_price=5_000,
             vat_rate="0%", vat_rate_bp=0, vat_amount=0, line_total=5_000),
    ]
    subtotal = sum(item["unit_price"] * item["quantity"] for item in lines)
    vat_total = sum(item["vat_amount"] for item in lines)
    invoice = Invoice(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        contact_id=contact.id,
        entity_id=entity.id,
        status="sent",
        issue_date=date(2026, 1, 10),
        due_date=date(2026, 2, 9),
        subtotal=subtotal,
        vat_total=vat_total,
        total=subtotal + vat_total,
        currency="GBP",
        buyer_reference=buyer_reference,
        payment_means_code="30",
        notes="Thank you for your business",
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(invoice)
    await db.flush()
    for index, item in enumerate(lines):
        db.add(
            InvoiceLine(
                id=uuid.uuid4(),
                invoice_id=invoice.id,
                description=item["description"],
                quantity=item["quantity"],
                unit_price=item["unit_price"],
                vat_rate=item["vat_rate"],
                vat_rate_bp=item["vat_rate_bp"],
                vat_amount=item["vat_amount"],
                line_total=item["line_total"],
                revenue_account_code="4000",
                sort_order=index,
            )
        )

    # The journal the invoice would post on approval — metadata the report
    # engine never needs, but the real book always has.
    txn = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        contact_id=contact.id,
        reference="JE-2026-0001",
        description="Sales invoice INV-2026-0001",
        status="posted",
        effective_date=date(2026, 1, 10),
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(txn)
    await db.flush()
    for acc, debit, credit in [
        (ar, subtotal + vat_total, 0),
        (revenue, 0, subtotal),
        (vat, 0, vat_total),
    ]:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=txn.id,
                account_id=acc.id,
                debit_amount=debit,
                credit_amount=credit,
                created_at=NOW,
            )
        )
    await db.flush()
    return entity, contact, invoice


def _client(db):
    from httpx import ASGITransport, AsyncClient

    from src.config.database import get_db
    from src.index import app

    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _get(db, invoice_id, **params):
    async with _client(db) as client:
        try:
            return await client.get(
                f"/api/v1/invoices/{invoice_id}/e-invoice", params=params
            )
        finally:
            from src.config.database import get_db
            from src.index import app

            app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_the_ubl_document_is_generated_from_the_stored_rows(db) -> None:
    from src.services.e_invoice import CAC_NS, CBC_NS, UBL_NS

    _, _, invoice = await _seed(db)

    response = await _get(db, invoice.id)

    assert response.status_code == 200, response.text
    root = ET.fromstring(response.content)
    ns = {"": UBL_NS, "cac": CAC_NS, "cbc": CBC_NS}
    assert root.find("cbc:ID", ns).text == "INV-2026-0001"
    assert root.find("cbc:BuyerReference", ns).text == "PO-778"
    totals = root.find("cac:LegalMonetaryTotal", ns)
    assert totals.find("cbc:TaxExclusiveAmount", ns).text == "1050.00"
    assert totals.find("cbc:TaxInclusiveAmount", ns).text == "1250.00"
    categories = {
        category.find("cbc:ID", ns).text
        for category in root.findall("cac:TaxTotal/cac:TaxSubtotal/cac:TaxCategory", ns)
    }
    assert categories == {"S", "Z"}


@pytest.mark.asyncio
async def test_the_cii_document_carries_the_facturx_guideline(db) -> None:
    from src.services.e_invoice import CII_RAM, CII_RSM

    _, _, invoice = await _seed(db)

    response = await _get(db, invoice.id, format="cii", profile="facturx")

    assert response.status_code == 200, response.text
    root = ET.fromstring(response.content)
    ns = {"rsm": CII_RSM, "ram": CII_RAM}
    guideline = root.find(
        "rsm:ExchangedDocumentContext/"
        "ram:GuidelineSpecifiedDocumentContextParameter/ram:ID",
        ns,
    )
    assert guideline.text.endswith("urn:factur-x.eu:1p0:en16931")


@pytest.mark.asyncio
async def test_generation_archives_the_document_once(db) -> None:
    from src.models.document import Document

    _, _, invoice = await _seed(db)

    first = await _get(db, invoice.id)
    second = await _get(db, invoice.id)
    assert first.status_code == second.status_code == 200

    rows = list(
        (
            await db.execute(
                select(Document).where(Document.invoice_id == invoice.id)
            )
        ).scalars().all()
    )
    assert len(rows) == 1  # content-addressed: the second download reused it
    assert rows[0].content_type == "application/xml"
    assert rows[0].content == first.content


@pytest.mark.asyncio
async def test_a_draft_is_refused_through_http(db) -> None:
    from src.models.invoice import Invoice

    _, _, invoice = await _seed(db)
    invoice.status = "draft"
    invoice.reference = None
    await db.flush()

    response = await _get(db, invoice.id)

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "e_invoice_not_issued"


@pytest.mark.asyncio
async def test_facturx_without_a_buyer_reference_is_refused(db) -> None:
    _, _, invoice = await _seed(db, buyer_reference=None)

    response = await _get(db, invoice.id, profile="facturx")

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "e_invoice_invalid"
    assert "BR-FR-BUYER-REF" in {v["rule"] for v in detail["violations"]}


@pytest.mark.asyncio
async def test_the_dry_run_validates_without_producing_xml(db) -> None:
    _, _, invoice = await _seed(db)

    response = await _get(db, invoice.id, dry_run="true")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["totals"] == {
        "line_total": 105_000,
        "tax_total": 20_000,
        "grand_total": 125_000,
    }
