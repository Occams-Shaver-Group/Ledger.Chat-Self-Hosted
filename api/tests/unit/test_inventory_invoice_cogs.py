"""Point 6 — stock cost on the sales invoice: draft, journal, credits.

Two halves:

* the J O U R N A L builder, over a fake COA: a stocked line adds exactly one
  Dr Cost of Sales / Cr Stock pair, a service line adds none, and the item's
  own codes and account classes decide the accounts;
* the INVOICE service over a real in-memory SQLite schema: a draft stores the
  cost without moving stock, a foreign-currency line is refused, and a credit
  that closes the invoice returns the units while a goodwill-only partial
  credit (no named invoice line) does not.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from src.models.contact import Contact
from src.models.inventory import StockMovement
from src.models.invoice import Invoice, InvoiceLine
from src.services import coa_service
from src.services.inventory_service import InventoryService
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.tenancy.scope_enforcement import entity_scope
from src.validators.inventory import InventoryItemCreate
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate
from tests.unit.inventory_receipt_support import (
    ACCOUNTING_TABLES,
    BANK_ACCOUNT_CODE,
    seed_accounts,
)

ENTITY_ID = uuid.uuid4()
TODAY = date.today()


# ---------------------------------------------------------------------------
# A minimal schema for the invoice paths (the same DDL shape as the
# integration harnesses, plus the two stock tables)
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS contacts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36), type VARCHAR(10) NOT NULL,
        name VARCHAR(255) NOT NULL, company VARCHAR(255), email VARCHAR(255),
        phone VARCHAR(50), address_line1 VARCHAR(255), address_line2 VARCHAR(255),
        city VARCHAR(100), postcode VARCHAR(10), country VARCHAR(2) NOT NULL DEFAULT 'GB',
        vat_number VARCHAR(20), payment_terms VARCHAR(50) NOT NULL DEFAULT 'Net 30',
        default_gl_account_id CHAR(36), currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        status VARCHAR(10) NOT NULL DEFAULT 'active',
        total_invoiced INTEGER NOT NULL DEFAULT 0,
        total_paid INTEGER NOT NULL DEFAULT 0,
        total_owing INTEGER NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS documents (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36), created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invoices (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        reference VARCHAR(14) UNIQUE,
        contact_id CHAR(36) NOT NULL,
        transaction_id CHAR(36),
        entity_id CHAR(36),
        status VARCHAR(20) NOT NULL DEFAULT 'draft',
        issue_date DATE NOT NULL, due_date DATE NOT NULL,
        subtotal INTEGER NOT NULL, vat_total INTEGER NOT NULL, total INTEGER NOT NULL,
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        exchange_rate_e8 BIGINT, notes TEXT,
        sent_at DATETIME, viewed_at DATETIME, paid_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        buyer_reference VARCHAR(100), payment_means_code VARCHAR(3),
        vat_exemption_reason VARCHAR(500)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS invoice_lines (
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36) NOT NULL,
        description VARCHAR(500) NOT NULL,
        quantity INTEGER NOT NULL DEFAULT 1,
        unit_price INTEGER NOT NULL,
        vat_rate VARCHAR(120) NOT NULL,
        vat_rate_bp INTEGER, tax_jurisdiction_id CHAR(36),
        reverse_charge BOOLEAN NOT NULL DEFAULT 0,
        vat_amount INTEGER NOT NULL DEFAULT 0,
        line_total INTEGER NOT NULL DEFAULT 0,
        revenue_account_code VARCHAR(10),
        inventory_item_id CHAR(36), cost_pence INTEGER,
        sort_order INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS credit_notes (
        created_by CHAR(36), entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        invoice_id CHAR(36) NOT NULL,
        reference VARCHAR(14) UNIQUE,
        contact_id CHAR(36) NOT NULL,
        total INTEGER NOT NULL, reason TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS credit_note_lines (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        credit_note_id CHAR(36) NOT NULL,
        invoice_line_id CHAR(36), item_id CHAR(36),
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
    CREATE TABLE IF NOT EXISTS inventory_items (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36), sku VARCHAR(64) NOT NULL, name VARCHAR(255) NOT NULL,
        quantity_on_hand INTEGER NOT NULL DEFAULT 0,
        unit_cost_pence INTEGER NOT NULL DEFAULT 0,
        inventory_account_code VARCHAR(10) NOT NULL DEFAULT '1200',
        cogs_account_code VARCHAR(10) NOT NULL DEFAULT '5000',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_by CHAR(36)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_movements (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36), item_id CHAR(36) NOT NULL,
        quantity_delta INTEGER NOT NULL,
        cost_pence INTEGER NOT NULL DEFAULT 0,
        movement_type VARCHAR(20) NOT NULL,
        transaction_id CHAR(36) UNIQUE,
        invoice_line_id CHAR(36), note TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_by CHAR(36)
    )
    """,
    *ACCOUNTING_TABLES,
]


@asynccontextmanager
async def _world():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as db:
        with entity_scope(None):
            await seed_accounts(db)
            yield db
    await engine.dispose()


async def _contact(db: AsyncSession) -> uuid.UUID:
    contact = Contact(
        id=uuid.uuid4(), type="customer", name="Riverside Cafe", country="GB"
    )
    db.add(contact)
    await db.commit()
    return contact.id


# ---------------------------------------------------------------------------
# build_invoice_postings — the COGS pair
# ---------------------------------------------------------------------------


def _posting_invoice(
    *, cost: int | None = 400, item_id: uuid.UUID | None = None, currency="GBP"
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        subtotal=5000,
        vat_total=1000,
        total=6000,
        currency=currency,
        exchange_rate_e8=None,
        lines=[
            SimpleNamespace(
                description="Widget",
                unit_price=5000,
                quantity=1,
                revenue_account_code="4000",
                vat_rate="20%",
                vat_rate_bp=2000,
                vat_amount=1000,
                reverse_charge=False,
                cost_pence=cost,
                inventory_item_id=item_id or uuid.uuid4(),
            )
        ],
    )


def _account(code: str, category: str, type_: str):
    return SimpleNamespace(id=uuid.uuid4(), code=code, category=category, type=type_)


def _wire_builder(monkeypatch, item: SimpleNamespace | None):
    """Fake the entity, the item row and a recording chart of accounts."""
    accounts = {
        "1100": _account("1100", "Asset", "CurrentAsset"),
        "4000": _account("4000", "Revenue", "Revenue"),
        "2210": _account("2210", "Liability", "CurrentLiability"),
        "1200": _account("1200", "Asset", "CurrentAsset"),
        "5000": _account("5000", "Expense", "DirectCost"),
        "5100": _account("5100", "Expense", "DirectCost"),
        "1210": _account("1210", "Asset", "CurrentAsset"),
    }
    recorded: dict = {"codes": [], "accounts": accounts}

    async def fake_get_account(db, code, *, entity_id=None):
        recorded["codes"].append(code)
        return accounts.get(code)

    async def fake_get(model, pk, **kwargs):
        from src.models.entity import Entity
        from src.models.inventory import InventoryItem

        if model is Entity:
            return SimpleNamespace(currency="GBP")
        if model is InventoryItem:
            return item
        return None

    db = AsyncMock()
    db.get = AsyncMock(side_effect=fake_get)
    monkeypatch.setattr(
        coa_service.CoaService, "get_account_by_code", fake_get_account
    )
    monkeypatch.setattr(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=ENTITY_ID)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value="vat")
    )
    return db, recorded


def _item(cogs_code="5000", inventory_code="1200") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        sku="W-1",
        cogs_account_code=cogs_code,
        inventory_account_code=inventory_code,
    )


@pytest.mark.asyncio
async def test_a_stocked_line_adds_dr_cogs_and_cr_stock(monkeypatch) -> None:
    item = _item()
    db, recorded = _wire_builder(monkeypatch, item)

    postings = await InvoiceService.build_invoice_postings(
        db, _posting_invoice(cost=400, item_id=item.id)
    )

    by_code = {recorded["accounts"][code].id: code for code in recorded["accounts"]}
    legs = [
        (by_code[p.account_id], p.debit_amount, p.credit_amount)
        for p in postings
    ]
    assert ("5000", 400, 0) in legs
    assert ("1200", 0, 400) in legs
    # The sale's own legs are unchanged, and the entry still balances.
    assert ("1100", 6000, 0) in legs
    assert ("4000", 0, 5000) in legs
    assert ("2210", 0, 1000) in legs
    assert sum(p.debit_amount for p in postings) == sum(
        p.credit_amount for p in postings
    ) == 6400


@pytest.mark.asyncio
async def test_a_service_line_adds_no_cogs_legs(monkeypatch) -> None:
    db, recorded = _wire_builder(monkeypatch, item=None)

    postings = await InvoiceService.build_invoice_postings(
        db, _posting_invoice(cost=None, item_id=None)
    )

    assert "5000" not in recorded["codes"]
    assert "1200" not in recorded["codes"]
    assert sum(p.debit_amount for p in postings) == 6000
    assert sum(p.credit_amount for p in postings) == 6000


@pytest.mark.asyncio
async def test_the_items_own_account_codes_are_honoured(monkeypatch) -> None:
    item = _item(cogs_code="5100", inventory_code="1210")
    db, recorded = _wire_builder(monkeypatch, item)

    postings = await InvoiceService.build_invoice_postings(
        db, _posting_invoice(cost=700, item_id=item.id)
    )

    by_code = {recorded["accounts"][code].id: code for code in recorded["accounts"]}
    legs = [
        (by_code[p.account_id], p.debit_amount, p.credit_amount)
        for p in postings
    ]
    assert ("5100", 700, 0) in legs
    assert ("1210", 0, 700) in legs
    assert "5000" not in [leg[0] for leg in legs]
    assert "1200" not in [leg[0] for leg in legs]


@pytest.mark.asyncio
async def test_a_cogs_account_of_the_wrong_class_is_refused(monkeypatch) -> None:
    item = _item(cogs_code="5100")
    db, recorded = _wire_builder(monkeypatch, item)
    # 5100 is a Revenue account on this chart: it cannot be debited as cost.
    recorded["accounts"]["5100"] = _account("5100", "Revenue", "Revenue")

    with pytest.raises(InvoiceServiceError) as refusal:
        await InvoiceService.build_invoice_postings(
            db, _posting_invoice(cost=400, item_id=item.id)
        )

    assert refusal.value.status_code == 422
    assert refusal.value.error_type == "invoice_cogs_account_invalid"


# ---------------------------------------------------------------------------
# Draft creation — stores the cost, moves nothing
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_draft_stores_the_cost_without_moving_stock(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService, "_entity_scope_for", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value="none")
    )
    monkeypatch.setattr(
        InvoiceService, "_update_contact_balance", AsyncMock()
    )

    async with _world() as db:
        contact_id = await _contact(db)
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-1", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 10, 200, bank_account_code=BANK_ACCOUNT_CODE
        )

        result = await InvoiceService.create_invoice(
            db,
            InvoiceCreate(
                contact_id=contact_id,
                issue_date=TODAY,
                due_date=TODAY,
                lines=[
                    InvoiceLineCreate(
                        description="Widget",
                        quantity=2,
                        unit_price=5000,
                        inventory_item_id=created.id,
                    )
                ],
            ),
        )

        assert result.lines[0].inventory_item_id == created.id
        assert result.lines[0].cost_pence == 400  # 2 × 200 pence
        shelf = await InventoryService.get_item(db, created.id)
        assert shelf.quantity_on_hand == 10  # a draft leaves the shelf alone


@pytest.mark.asyncio
async def test_a_draft_beyond_the_shelf_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService, "_entity_scope_for", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value="none")
    )

    async with _world() as db:
        contact_id = await _contact(db)
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-2", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 1, 200, bank_account_code=BANK_ACCOUNT_CODE
        )

        with pytest.raises(InvoiceServiceError) as refusal:
            await InvoiceService.create_invoice(
                db,
                InvoiceCreate(
                    contact_id=contact_id,
                    issue_date=TODAY,
                    due_date=TODAY,
                    lines=[
                        InvoiceLineCreate(
                            description="Widget",
                            quantity=2,
                            unit_price=5000,
                            inventory_item_id=created.id,
                        )
                    ],
                ),
            )
        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "insufficient_stock"


@pytest.mark.asyncio
async def test_a_stocked_line_on_a_foreign_invoice_is_refused(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService, "_entity_scope_for", AsyncMock(return_value=ENTITY_ID)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value="none")
    )
    entity = SimpleNamespace(
        id=ENTITY_ID, currency="GBP", tax_system="none", name="Test Co"
    )

    async with _world() as db:
        contact_id = await _contact(db)
        real_get = db.get

        async def fake_get(model, pk, **kwargs):
            from src.models.entity import Entity

            if model is Entity:
                return entity
            return await real_get(model, pk, **kwargs)

        db.get = fake_get

        with pytest.raises(InvoiceServiceError) as refusal:
            await InvoiceService.create_invoice(
                db,
                InvoiceCreate(
                    contact_id=contact_id,
                    issue_date=TODAY,
                    due_date=TODAY,
                    currency="EUR",
                    exchange_rate="0.85",
                    lines=[
                        InvoiceLineCreate(
                            description="Widget",
                            quantity=1,
                            unit_price=5000,
                            inventory_item_id=uuid.uuid4(),
                        )
                    ],
                ),
            )
        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "inventory_item_foreign_currency"


# ---------------------------------------------------------------------------
# Credits — full returns the units, partial does not
# ---------------------------------------------------------------------------


async def _issued_invoice(db: AsyncSession):
    """An invoice for 2 widgets at £25, already issued from a shelf of 10."""
    contact_id = await _contact(db)
    created = await InventoryService.create_item(
        db, InventoryItemCreate(sku=f"W-{uuid.uuid4().hex[:6]}", name="Widget")
    )
    await InventoryService.receive_stock(
        db, created.id, 10, 200, bank_account_code=BANK_ACCOUNT_CODE
    )

    invoice_id = uuid.uuid4()
    line = InvoiceLine(
        id=uuid.uuid4(),
        invoice_id=invoice_id,
        description="Widget",
        quantity=2,
        unit_price=2500,
        vat_rate="0%",
        vat_rate_bp=0,
        vat_amount=0,
        line_total=5000,
        sort_order=0,
        inventory_item_id=created.id,
        cost_pence=400,
    )
    invoice = Invoice(
        id=invoice_id,
        contact_id=contact_id,
        status="sent",
        issue_date=TODAY,
        due_date=TODAY,
        subtotal=5000,
        vat_total=0,
        total=5000,
        currency="GBP",
        exchange_rate_e8=None,
        lines=[line],
    )
    db.add(invoice)
    await db.commit()
    await InventoryService.issue_for_sale(db, line)
    return invoice, created


@pytest.mark.asyncio
async def test_a_full_credit_returns_the_units(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService, "_post_credit_note_to_gl", AsyncMock()
    )
    monkeypatch.setattr(InvoiceService, "_update_contact_balance", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 8

        await InvoiceService.create_credit_note(
            db, invoice.id, reason="returned"
        )

        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        returns = (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale_return"
                )
            )
        ).scalars().all()
        assert len(returns) == 1


@pytest.mark.asyncio
async def test_a_partial_credit_does_not_return_the_units(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService, "_post_credit_note_to_gl", AsyncMock()
    )
    monkeypatch.setattr(InvoiceService, "_update_contact_balance", AsyncMock())
    monkeypatch.setattr(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value="none")
    )

    async with _world() as db:
        invoice, item = await _issued_invoice(db)

        await InvoiceService.create_credit_note(
            db,
            invoice.id,
            reason="one returned",
            lines=[
                InvoiceLineCreate(
                    description="One widget",
                    quantity=1,
                    unit_price=2500,
                )
            ],
        )

        # Point 7 — this line names NO invoice line, so it is a goodwill
        # line: value moves, stock does not. (A line that NAMES the invoice
        # line returns its units; see test_credit_note_lines.py.)
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 8
        returns = (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale_return"
                )
            )
        ).scalars().all()
        assert returns == []
