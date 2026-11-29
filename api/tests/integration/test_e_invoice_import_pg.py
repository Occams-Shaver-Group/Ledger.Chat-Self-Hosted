"""F64-2b — the supplier import against a REAL Postgres (deployed schema + 039).

Skipped unless ``CASH_BASIS_TEST_DATABASE_URL`` names a scratch database (the
same variable and the same scratch rule as F64-1/F64-2a).
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone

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
                "refusing to run against a database that holds entities"
            )
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
        yield session
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
    await engine.dispose()


async def _seed(db, *, similar_supplier=False):
    from src.models.account import Account
    from src.models.contact import Contact
    from src.models.entity import Entity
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

    account("1010", "Bank Current Account", "Asset", "Bank")
    account("1100", "Trade Debtors", "Asset", "CurrentAsset")
    account("2000", "Trade Creditors", "Liability", "CurrentLiability")
    account("2210", "Output VAT", "Liability", "CurrentLiability")
    account("2220", "Input VAT", "Liability", "CurrentLiability")
    account("4000", "Sales", "Revenue", "Revenue")
    account("5000", "Office Costs", "Expense", "Expense")
    account("6100", "Travel", "Expense", "Expense")

    if similar_supplier:
        db.add(
            Contact(
                id=uuid.uuid4(),
                entity_id=entity.id,
                type="supplier",
                name="Contoso Supply Ltd",
                country="GB",
                currency="GBP",
            )
        )
    await db.flush()
    return entity


def _supplier_xml(
    *,
    number="SUP-2026-0042",
    category="S",
    rate_bp=2000,
    tax=20_000,
    net=100_000,
    syntax="ubl",
):
    from src.services.e_invoice import EInvoice, EInvoiceService, Line, Party, TaxSubtotal

    document = EInvoice(
        profile="en16931",
        number=number,
        issue_date=date(2026, 3, 1),
        due_date=date(2026, 3, 31),
        currency="GBP",
        buyer_reference=None,
        payment_means_code=None,
        payment_terms=None,
        note=None,
        exemption_reason="Exempt supply" if category == "E" else None,
        seller=Party(
            "Contoso Supplies", "9 Supplier Way", "Manchester", "M1 1AA", "GB",
            None, "GB111222333",
        ),
        buyer=Party(
            "Blue Harbour Ltd", "1 Harbour Road", "Bristol", "BS1 4AA", "GB",
            "01234567", "GB123456789",
        ),
        lines=(Line(1, "Consulting", 1, net, net, category, rate_bp, tax),),
        tax_subtotals=(TaxSubtotal(category, rate_bp, net, tax),),
        seller_vat_registered=True,
        line_total=net,
        tax_total=tax,
        grand_total=net + tax,
        due=net + tax,
    )
    if syntax == "cii":
        return EInvoiceService.to_cii(document)
    return EInvoiceService.to_ubl(document)


def _client(db):
    from httpx import ASGITransport, AsyncClient

    from src.config.database import get_db
    from src.index import app

    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _post(db, payload, **form):
    data = {"expense_account_code": "5000", **form}
    async with _client(db) as client:
        try:
            return await client.post(
                "/api/v1/invoices/import-e-invoice",
                files={"file": ("supplier.xml", payload, "application/xml")},
                data=data,
            )
        finally:
            from src.config.database import get_db
            from src.index import app

            app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_a_supplier_ubl_becomes_a_balanced_draft_bill(db) -> None:
    from src.models.account import Account
    from src.models.document import Document
    from src.models.transaction import Posting, Transaction

    await _seed(db)

    response = await _post(db, _supplier_xml(), create_supplier="true")

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "draft"
    assert body["supplier"]["created"] is True
    assert body["vat_groups"] == [
        {"rate_bp": 2000, "rate": "20", "category": "S", "base": 100_000, "tax": 20_000}
    ]

    txn = (
        await db.execute(
            select(Transaction).where(
                Transaction.id == uuid.UUID(body["transaction_id"])
            )
        )
    ).scalars().first()
    assert txn is not None
    assert txn.status == "draft"
    assert txn.document_reference == "SUP-2026-0042"
    assert txn.currency == "GBP"
    assert txn.counterparty_required is True
    assert "due 2026-03-31" in (txn.description or "")

    rows = (
        await db.execute(
            select(Posting, Account)
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == txn.id)
        )
    ).all()
    by_code = {
        account.code: (posting.debit_amount, posting.credit_amount)
        for posting, account in rows
    }
    assert by_code == {
        "5000": (100_000, 0),
        "2220": (20_000, 0),
        "2000": (0, 120_000),
    }
    assert sum(d for d, _ in by_code.values()) == sum(c for _, c in by_code.values())

    doc = (
        await db.execute(
            select(Document).where(Document.transaction_id == txn.id)
        )
    ).scalars().first()
    assert doc is not None
    assert doc.content_type == "application/xml"


@pytest.mark.asyncio
async def test_a_second_import_of_the_same_bill_is_409(db) -> None:
    await _seed(db)
    payload = _supplier_xml()

    first = await _post(db, payload, create_supplier="true")
    second = await _post(db, payload, create_supplier="true")

    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "e_invoice_import_duplicate"


@pytest.mark.asyncio
async def test_a_cii_supplier_invoice_imports_too(db) -> None:
    await _seed(db)

    response = await _post(
        db, _supplier_xml(number="SUP-2026-0099", syntax="cii"),
        create_supplier="true",
    )

    assert response.status_code == 201, response.text
    assert response.json()["reference"] == "SUP-2026-0099"


@pytest.mark.asyncio
async def test_an_exempt_line_posts_no_input_vat(db) -> None:
    from src.models.account import Account
    from src.models.transaction import Posting

    await _seed(db)
    response = await _post(
        db,
        _supplier_xml(number="SUP-2026-0100", category="E", rate_bp=0, tax=0),
        create_supplier="true",
    )

    assert response.status_code == 201, response.text
    txn_id = uuid.UUID(response.json()["transaction_id"])
    rows = (
        await db.execute(
            select(Posting, Account)
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == txn_id)
        )
    ).all()
    codes = {account.code for _, account in rows}
    assert codes == {"5000", "2000"}


@pytest.mark.asyncio
async def test_a_near_duplicate_supplier_is_a_question(db) -> None:
    await _seed(db, similar_supplier=True)

    response = await _post(db, _supplier_xml(number="SUP-2026-0101"))

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "e_invoice_import_supplier_unknown"
    assert detail["candidates"] == ["Contoso Supply Ltd"]
