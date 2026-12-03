"""Point 7 — a credit note that names the invoice lines it returns.

The gap this closes: a partial credit used to reverse cost VALUE pro-rata and
return NO quantity, because nothing on the note said which invoice line came
back, and the stock restore was marker-based (it fired once and never again).
A line now names the invoice line and a quantity, so the same facts hold:

* the revenue/VAT reversed is exactly those lines (its own journal, not a
  scaled invoice), and the cost reversed is the EXACT stored cost of those
  units — ``round_half_up(cost × quantity / line.quantity)``, with the closing
  units taking the remainder so the cumulative reversal is to the penny;
* the quantity goes back on the shelf, and "what may still come back" is
  arithmetic — ``issued (sale) - returned (sale_return)`` per line — not a
  note marker, so a second partial can restore the second batch.

Every test runs against a real in-memory SQLite schema with real rows: the
properties are ledger facts (a movement exists, a shelf moved, a journal
balances), which a mock could only pretend to have.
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
from src.models.invoice import CreditNote, CreditNoteLine, Invoice, InvoiceLine
from src.services import coa_service
from src.services.inventory_service import InventoryService, InventoryServiceError
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.tenancy.scope_enforcement import entity_scope
from src.validators.inventory import InventoryItemCreate
from src.validators.invoice import CreditNoteLineCreate
from tests.unit.inventory_receipt_support import (
    ACCOUNTING_TABLES,
    BANK_ACCOUNT_CODE,
    seed_accounts,
)

ENTITY_ID = uuid.uuid4()
TODAY = date.today()


# ---------------------------------------------------------------------------
# A minimal schema for the invoice + credit-note paths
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


def _patch_tax(monkeypatch) -> None:
    """A VAT entity with the legacy (NULL) entity scope, and no balance calls."""
    monkeypatch.setattr(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value="vat")
    )
    monkeypatch.setattr(InvoiceService, "_update_contact_balance", AsyncMock())


async def _issued_invoice(
    db: AsyncSession,
    *,
    quantity: int = 3,
    unit_price: int = 2500,
    unit_cost: int = 200,
    with_item: bool = True,
    revenue_account_code: str | None = None,
):
    """An invoice for ``quantity`` widgets at ``unit_price``, already issued.

    The shelf starts at 10 units at ``unit_cost`` each, so issuing leaves
    ``10 - quantity`` and a return must put back exactly what it names.
    ``with_item=False`` makes it a service line (no stock behind it).
    """
    contact_id = await _contact(db)
    item = None
    if with_item:
        item = await InventoryService.create_item(
            db,
            InventoryItemCreate(sku=f"W-{uuid.uuid4().hex[:6]}", name="Widget"),
        )
        await InventoryService.receive_stock(
            db, item.id, 10, unit_cost, bank_account_code=BANK_ACCOUNT_CODE
        )

    invoice_id = uuid.uuid4()
    line = InvoiceLine(
        id=uuid.uuid4(),
        invoice_id=invoice_id,
        description="Widget" if with_item else "Consulting",
        quantity=quantity,
        unit_price=unit_price,
        vat_rate="20%",
        vat_rate_bp=2000,
        vat_amount=unit_price * quantity // 5,
        line_total=(unit_price * quantity)
        + (unit_price * quantity // 5),
        sort_order=0,
        revenue_account_code=revenue_account_code,
        inventory_item_id=item.id if item is not None else None,
        cost_pence=(quantity * unit_cost) if item is not None else None,
    )
    net = unit_price * quantity
    vat = net // 5
    invoice = Invoice(
        id=invoice_id,
        contact_id=contact_id,
        status="sent",
        issue_date=TODAY,
        due_date=TODAY,
        subtotal=net,
        vat_total=vat,
        total=net + vat,
        currency="GBP",
        exchange_rate_e8=None,
        lines=[line],
    )
    db.add(invoice)
    await db.commit()
    if item is not None:
        # Approval commits the issue with its journal; a test that later
        # rolls a credit note back must not roll the SALE back with it.
        await InventoryService.issue_for_sale(db, line)
        await db.commit()
    return invoice, item


async def _returns(db: AsyncSession) -> list[StockMovement]:
    return list(
        (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale_return"
                )
            )
        ).scalars().all()
    )


# ---------------------------------------------------------------------------
# A partial credit that names one unit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_partial_credit_returning_one_of_three_units(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        line = invoice.lines[0]
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 7

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            reason="one came back",
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=1)],
        )

        # Exactly one unit is back, at exactly one third of the stored cost.
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 8
        returns = await _returns(db)
        assert [(m.quantity_delta, m.cost_pence) for m in returns] == [(1, 200)]
        assert returns[0].invoice_line_id == line.id
        # £25.00 + £5.00 VAT, and the invoice is still sent: 1 of 3 is partial.
        assert credit.total == -3000
        assert credit.lines[0].cost_pence == 200
        assert credit.lines[0].net_pence == 2500
        assert credit.lines[0].vat_pence == 500
        assert credit.lines[0].invoice_line_id == line.id
        stored = await db.get(Invoice, invoice.id)
        assert stored.status == "sent"


@pytest.mark.asyncio
async def test_the_second_partial_returns_the_rest_and_closes(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        line = invoice.lines[0]

        await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=1)],
        )
        second = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=2)],
        )

        # 2 units at £25.00 + £5.00 VAT each.
        assert second.total == -6000
        # The closing units take the cost REMAINDER: 600 - 200 = 400, so the
        # cumulative reversal is the line's cost to the penny.
        assert second.lines[0].cost_pence == 400
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        returns = await _returns(db)
        assert sorted((m.quantity_delta, m.cost_pence) for m in returns) == [
            (1, 200),
            (2, 400),
        ]
        stored = await db.get(Invoice, invoice.id)
        assert stored.status == "cancelled"


@pytest.mark.asyncio
async def test_cumulative_over_return_is_refused_by_name(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        line = invoice.lines[0]

        await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=2)],
        )

        with pytest.raises(InvoiceServiceError) as refusal:
            await InvoiceService.create_credit_note(
                db,
                invoice.id,
                lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=2)],
            )

        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "invoice_over_credited_quantity"
        assert "Widget" in refusal.value.message
        assert "1 of 3" in refusal.value.message
        # Nothing was written by the refused note.
        notes = (
            await db.execute(select(CreditNote).where(CreditNote.invoice_id == invoice.id))
        ).scalars().all()
        assert len(notes) == 1
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 9


@pytest.mark.asyncio
async def test_a_service_line_returns_nothing(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, _ = await _issued_invoice(db, with_item=False)
        line = invoice.lines[0]

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=1)],
        )

        # Revenue and VAT reverse; there is no stock to move.
        assert credit.total == -3000
        assert credit.lines[0].item_id is None
        assert credit.lines[0].cost_pence == 0
        assert await _returns(db) == []


@pytest.mark.asyncio
async def test_a_goodwill_line_posts_but_moves_no_stock(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            reason="goodwill discount",
            lines=[
                CreditNoteLineCreate(
                    description="Goodwill", quantity=1, unit_price=1000, vat_rate="20%"
                )
            ],
        )

        # Value moves (£10.00 + £2.00 VAT), stock does not.
        assert credit.total == -1200
        assert credit.lines[0].invoice_line_id is None
        assert credit.lines[0].item_id is None
        assert credit.lines[0].cost_pence == 0
        assert await _returns(db) == []
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 7


@pytest.mark.asyncio
async def test_a_named_line_of_an_unknown_invoice_line_is_refused(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, _ = await _issued_invoice(db)

        with pytest.raises(InvoiceServiceError) as refusal:
            await InvoiceService.create_credit_note(
                db,
                invoice.id,
                lines=[CreditNoteLineCreate(invoice_line_id=uuid.uuid4(), quantity=1)],
            )

        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "invoice_credit_line_unknown"


# ---------------------------------------------------------------------------
# The exact journal
# ---------------------------------------------------------------------------


def _account(code: str, category: str, type_: str) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), code=code, category=category, type=type_)


def _wire_chart(monkeypatch) -> dict[str, SimpleNamespace]:
    accounts = {
        "1100": _account("1100", "Asset", "CurrentAsset"),
        "4000": _account("4000", "Revenue", "Revenue"),
        "4100": _account("4100", "Revenue", "Revenue"),
        "2210": _account("2210", "Liability", "CurrentLiability"),
        "2220": _account("2220", "Liability", "CurrentLiability"),
        "2000": _account("2000", "Liability", "CurrentLiability"),
        "1010": _account("1010", "Asset", "Bank"),
        "1200": _account("1200", "Asset", "CurrentAsset"),
        "5000": _account("5000", "Expense", "DirectCost"),
    }

    async def fake_get_account(db, code, *, entity_id=None):
        return accounts.get(code)

    monkeypatch.setattr(
        coa_service.CoaService, "get_account_by_code", fake_get_account
    )
    return accounts


@pytest.mark.asyncio
async def test_the_line_named_journal_balances_and_uses_the_exact_accounts(
    monkeypatch,
) -> None:
    _patch_tax(monkeypatch)
    accounts = _wire_chart(monkeypatch)
    captured: dict = {}

    created = SimpleNamespace(id=uuid.uuid4())

    async def fake_create(db, tx, **kwargs):
        captured["postings"] = tx.postings
        return created

    async def fake_post(db, tx_id):
        return created

    monkeypatch.setattr(
        "src.services.transaction_service.TransactionService.create_transaction",
        fake_create,
    )
    monkeypatch.setattr(
        "src.services.transaction_service.TransactionService.post_transaction",
        fake_post,
    )

    async with _world() as db:
        contact_id = await _contact(db)
        item = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-J", name="Widget")
        )
        await InventoryService.receive_stock(
            db, item.id, 10, 400, bank_account_code=BANK_ACCOUNT_CODE
        )
        invoice_id = uuid.uuid4()
        stock_line = InvoiceLine(
            id=uuid.uuid4(),
            invoice_id=invoice_id,
            description="Widget",
            quantity=1,
            unit_price=5000,
            vat_rate="20%",
            vat_rate_bp=2000,
            vat_amount=1000,
            line_total=6000,
            sort_order=0,
            revenue_account_code="4000",
            inventory_item_id=item.id,
            cost_pence=400,
        )
        service_line = InvoiceLine(
            id=uuid.uuid4(),
            invoice_id=invoice_id,
            description="Advice",
            quantity=1,
            unit_price=3000,
            vat_rate="20%",
            vat_rate_bp=2000,
            vat_amount=600,
            line_total=3600,
            sort_order=1,
            revenue_account_code="4100",
            inventory_item_id=None,
            cost_pence=None,
        )
        invoice = Invoice(
            id=invoice_id,
            contact_id=contact_id,
            status="sent",
            issue_date=TODAY,
            due_date=TODAY,
            subtotal=8000,
            vat_total=1600,
            total=9600,
            currency="GBP",
            exchange_rate_e8=None,
            lines=[stock_line, service_line],
        )
        db.add(invoice)
        await db.commit()
        await InventoryService.issue_for_sale(db, stock_line)

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[
                CreditNoteLineCreate(invoice_line_id=stock_line.id, quantity=1),
                CreditNoteLineCreate(invoice_line_id=service_line.id, quantity=1),
            ],
        )

        assert credit.total == -9600
        by_code = {accounts[code].id: code for code in accounts}
        legs = [
            (by_code[p.account_id], p.debit_amount, p.credit_amount)
            for p in captured["postings"]
        ]
        # Cr AR for the credited gross; Dr each line's own revenue account;
        # Dr the VAT liability; Dr Inventory / Cr COGS for the exact cost.
        assert ("1100", 0, 9600) in legs
        assert ("4000", 5000, 0) in legs
        assert ("4100", 3000, 0) in legs
        assert ("2210", 1600, 0) in legs
        assert ("1200", 400, 0) in legs
        assert ("5000", 0, 400) in legs
        assert sum(p.debit_amount for p in captured["postings"]) == sum(
            p.credit_amount for p in captured["postings"]
        ) == 10000


# ---------------------------------------------------------------------------
# The no-lines path keeps its own behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_no_lines_closing_credit_restores_everything_once(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 7

        credit = await InvoiceService.create_credit_note(db, invoice.id)

        assert credit.total == -9000
        assert credit.lines == []
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        # The arithmetic — not a note marker — is the idempotency key.
        assert await InventoryService.restore_for_invoice(db, invoice) == 0
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10


@pytest.mark.asyncio
async def test_the_no_lines_default_is_the_remaining_gross(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        line = invoice.lines[0]

        first = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=1)],
        )
        assert first.total == -3000

        remainder = await InvoiceService.create_credit_note(db, invoice.id)

        # £90.00 was invoiced, £30.00 credited: the default is the rest.
        assert remainder.total == -6000
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        stored = await db.get(Invoice, invoice.id)
        assert stored.status == "cancelled"


@pytest.mark.asyncio
async def test_asking_for_the_same_return_twice_does_not_double_restore(
    monkeypatch,
) -> None:
    _patch_tax(monkeypatch)

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        line = invoice.lines[0]

        restored = await InventoryService.restore_lines(
            db, invoice, {line.id: 3}
        )
        assert restored == 1
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10

        # The same request a second time has nothing left to return: the
        # arithmetic refuses it instead of putting another 3 units back.
        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.restore_lines(db, invoice, {line.id: 3})

        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "stock_return_exceeds_issued"
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        assert len(await _returns(db)) == 1


@pytest.mark.asyncio
async def test_a_refused_journal_leaves_no_credit_note_and_no_movement(
    monkeypatch,
) -> None:
    """Point 9: the note, its lines, the movement and the journal are one unit."""
    _patch_tax(monkeypatch)

    async def refuse(db, invoice, total, **kwargs):
        await db.rollback()
        raise InvoiceServiceError(
            "journal refused", status_code=422, error_type="invoice_journal_refused"
        )

    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", refuse)

    async with _world() as db:
        invoice, item = await _issued_invoice(db)
        line = invoice.lines[0]
        item_id = item.id

        with pytest.raises(InvoiceServiceError) as refusal:
            await InvoiceService.create_credit_note(
                db,
                invoice.id,
                lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=1)],
            )

        assert refusal.value.error_type == "invoice_journal_refused"
        assert (await db.execute(select(CreditNote))).scalars().all() == []
        assert (await db.execute(select(CreditNoteLine))).scalars().all() == []
        assert await _returns(db) == []
        shelf = await InventoryService.get_item(db, item_id)
        assert shelf.quantity_on_hand == 7


@pytest.mark.asyncio
async def test_the_returned_lines_travel_with_the_credit_note(monkeypatch) -> None:
    _patch_tax(monkeypatch)
    monkeypatch.setattr(InvoiceService, "_post_credit_note_to_gl", AsyncMock())

    async with _world() as db:
        invoice, _ = await _issued_invoice(db)
        line = invoice.lines[0]

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            lines=[CreditNoteLineCreate(invoice_line_id=line.id, quantity=1)],
        )

        stored = (
            await db.execute(
                select(CreditNoteLine).where(
                    CreditNoteLine.credit_note_id == credit.id
                )
            )
        ).scalars().all()
        assert len(stored) == 1
        assert stored[0].description == "Widget"
        assert stored[0].vat_rate == "20%"
        assert stored[0].net_pence == 2500
        assert stored[0].cost_pence == 200


# ---------------------------------------------------------------------------
# A closing credit returns EVERY remaining unit, so it must reverse EVERY
# remaining unit's cost — not only the units its lines name (point 8 × 6).
# ---------------------------------------------------------------------------


async def _two_line_invoice(db: AsyncSession):
    """A zero-priced stocked line beside a paid one, both issued.

    The shape the verifier reproduced: the zero-priced line contributes no
    gross, so a note that names only the paid line still closes the invoice
    while the zero-priced units are on the shelf. 2 units at £20.00 cost
    (4000) + 3 units at £20.00 cost (6000): 5 units, 10000 of cost.
    """
    contact_id = await _contact(db)
    item = await InventoryService.create_item(
        db, InventoryItemCreate(sku=f"W-{uuid.uuid4().hex[:6]}", name="Widget")
    )
    await InventoryService.receive_stock(
        db, item.id, 10, 2000, bank_account_code=BANK_ACCOUNT_CODE
    )

    invoice_id = uuid.uuid4()
    free_line = InvoiceLine(
        id=uuid.uuid4(),
        invoice_id=invoice_id,
        description="Free sample widget",
        quantity=2,
        unit_price=0,
        vat_rate="20%",
        vat_rate_bp=2000,
        vat_amount=0,
        line_total=0,
        sort_order=0,
        revenue_account_code="4000",
        inventory_item_id=item.id,
        cost_pence=4000,
    )
    paid_line = InvoiceLine(
        id=uuid.uuid4(),
        invoice_id=invoice_id,
        description="Widget",
        quantity=3,
        unit_price=2500,
        vat_rate="20%",
        vat_rate_bp=2000,
        vat_amount=1500,
        line_total=9000,
        sort_order=1,
        revenue_account_code="4000",
        inventory_item_id=item.id,
        cost_pence=6000,
    )
    invoice = Invoice(
        id=invoice_id,
        contact_id=contact_id,
        status="sent",
        issue_date=TODAY,
        due_date=TODAY,
        subtotal=7500,
        vat_total=1500,
        total=9000,
        currency="GBP",
        exchange_rate_e8=None,
        lines=[free_line, paid_line],
    )
    db.add(invoice)
    await db.commit()
    await InventoryService.issue_for_sale(db, free_line)
    await InventoryService.issue_for_sale(db, paid_line)
    await db.commit()
    return invoice, item, free_line, paid_line


def _capture_journal(monkeypatch) -> dict:
    created = SimpleNamespace(id=uuid.uuid4())
    captured: dict = {}

    async def fake_create(db, tx, **kwargs):
        captured["postings"] = tx.postings
        return created

    async def fake_post(db, tx_id):
        return created

    monkeypatch.setattr(
        "src.services.transaction_service.TransactionService.create_transaction",
        fake_create,
    )
    monkeypatch.setattr(
        "src.services.transaction_service.TransactionService.post_transaction",
        fake_post,
    )
    return captured


@pytest.mark.asyncio
async def test_a_closing_credit_reverses_the_cost_of_every_remaining_unit(
    monkeypatch,
) -> None:
    """Naming one line, closing the invoice: 5 units / 10000 of cost come
    back, so 10000 of cost must be reversed — a 6000 reversal would leave
    4000 of stock on the shelf that the ledger never booked."""
    _patch_tax(monkeypatch)
    accounts = _wire_chart(monkeypatch)
    captured = _capture_journal(monkeypatch)

    async with _world() as db:
        invoice, item, _free_line, paid_line = await _two_line_invoice(db)
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 5

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            reason="paid line came back",
            lines=[CreditNoteLineCreate(invoice_line_id=paid_line.id, quantity=3)],
        )

        # The paid line alone is the whole invoice gross, so the note closes.
        assert credit.total == -9000
        stored = await db.get(Invoice, invoice.id)
        assert stored.status == "cancelled"

        # Every remaining unit is back — 2 + 3 — and the movement cost agrees.
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        returns = await _returns(db)
        assert sum(m.quantity_delta for m in returns) == 5
        assert sum(m.cost_pence for m in returns) == 10000

        # The journal reverses the SAME 10000, not just the named line's 6000.
        by_code = {accounts[code].id: code for code in accounts}
        legs = [
            (by_code[p.account_id], p.debit_amount, p.credit_amount)
            for p in captured["postings"]
        ]
        assert ("1100", 0, 9000) in legs
        assert ("4000", 7500, 0) in legs
        assert ("2210", 1500, 0) in legs
        assert ("1200", 10000, 0) in legs
        assert ("5000", 0, 10000) in legs
        assert sum(p.debit_amount for p in captured["postings"]) == sum(
            p.credit_amount for p in captured["postings"]
        ) == 19000

        # The note's own line records the units it NAMED; the closing
        # remainder is a whole-reversal fact, reversed once because the
        # invoice can never be credited again.
        assert len(credit.lines) == 1
        assert credit.lines[0].invoice_line_id == paid_line.id
        assert credit.lines[0].cost_pence == 6000


@pytest.mark.asyncio
async def test_a_closing_credit_with_a_price_override_reverses_all_three_units(
    monkeypatch,
) -> None:
    """1 unit NAMED, 3 units RESTORED: the override prices the note to the
    whole invoice, so the closing reversal must cover all 3 units' cost."""
    _patch_tax(monkeypatch)
    accounts = _wire_chart(monkeypatch)
    captured = _capture_journal(monkeypatch)

    async with _world() as db:
        invoice, item = await _issued_invoice(db, quantity=3, unit_price=2500,
                                              unit_cost=200)
        line = invoice.lines[0]
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 7

        credit = await InvoiceService.create_credit_note(
            db,
            invoice.id,
            reason="price-adjusted return",
            lines=[
                CreditNoteLineCreate(
                    invoice_line_id=line.id,
                    quantity=1,
                    unit_price=7500,
                )
            ],
        )

        # £75.00 + £15.00 VAT = the whole £90.00 invoice: it closes.
        assert credit.total == -9000
        stored = await db.get(Invoice, invoice.id)
        assert stored.status == "cancelled"

        # 1 named unit, but all 3 remaining units are back at their cost.
        assert (await InventoryService.get_item(db, item.id)).quantity_on_hand == 10
        returns = await _returns(db)
        assert [(m.quantity_delta, m.cost_pence) for m in returns] == [(3, 600)]

        by_code = {accounts[code].id: code for code in accounts}
        legs = [
            (by_code[p.account_id], p.debit_amount, p.credit_amount)
            for p in captured["postings"]
        ]
        assert ("1200", 600, 0) in legs
        assert ("5000", 0, 600) in legs
        assert sum(p.debit_amount for p in captured["postings"]) == sum(
            p.credit_amount for p in captured["postings"]
        ) == 9600
        # The named line itself keeps its own (one unit's) cost.
        assert credit.lines[0].cost_pence == 200
