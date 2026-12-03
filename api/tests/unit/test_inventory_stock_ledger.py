"""Point 6 — the stock ledger itself, over a real in-memory SQLite schema.

The service is exercised with real rows rather than mocked sessions because
the properties being proved are row-level facts: a weighted average survives
two receipts, an issue decrements the shelf by exactly the units sold, and
the partial UNIQUE on sale movement per ``invoice_line_id`` makes issuance
exactly-once (returns may share the link, point 7). A mock could only
assert that the code called add(); these assert what the ledger then says.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.inventory import InventoryItem, StockMovement
from src.services.inventory_service import (
    InsufficientStockError,
    InventoryItemNotFoundError,
    InventoryService,
    StockAlreadyIssuedError,
)
from src.tenancy.scope_enforcement import entity_scope
from src.validators.inventory import InventoryItemCreate
from tests.unit.inventory_receipt_support import (
    ACCOUNTING_TABLES,
    BANK_ACCOUNT_CODE,
    seed_accounts,
)

_SQLITE_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS inventory_items (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        sku VARCHAR(64) NOT NULL,
        name VARCHAR(255) NOT NULL,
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
        entity_id CHAR(36),
        item_id CHAR(36) NOT NULL,
        quantity_delta INTEGER NOT NULL,
        cost_pence INTEGER NOT NULL DEFAULT 0,
        movement_type VARCHAR(20) NOT NULL,
        transaction_id CHAR(36) UNIQUE,
        invoice_line_id CHAR(36),
        note TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_by CHAR(36)
    )
    """,
    *ACCOUNTING_TABLES,
]


@asynccontextmanager
async def _ledger(entity_id: uuid.UUID | None = None):
    """A fresh stock ledger, scoped to ``entity_id`` (None = legacy scope)."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_random_uuid(dbapi_conn, _record) -> None:
        # Hex, like the other SQLite harnesses: the Uuid type binds a UUID as
        # 32 hex chars on a non-native dialect, so a server default returning
        # the dashed form would make the row unreachable by its own PK.
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as db:
        with entity_scope(entity_id):
            await seed_accounts(db, entity_id)
            yield db
    await engine.dispose()


def _sale_line(item_id: uuid.UUID, quantity: int, cost: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        inventory_item_id=item_id,
        quantity=quantity,
        cost_pence=cost,
    )


def _invoice(line: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), lines=[line])


# ---------------------------------------------------------------------------
# Weighted-average receipts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_receipts_at_different_costs_set_the_weighted_average() -> None:
    async with _ledger() as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-1", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 10, 300, bank_account_code=BANK_ACCOUNT_CODE
        )
        await InventoryService.receive_stock(
            db, created.id, 10, 500, bank_account_code=BANK_ACCOUNT_CODE
        )

        item = await InventoryService.get_item(db, created.id)

        assert item.quantity_on_hand == 20
        # (10 × 300 + 10 × 500) / 20 = 400 pence
        assert item.unit_cost_pence == 400

        movements = (
            await db.execute(
                select(StockMovement).where(StockMovement.item_id == item.id)
            )
        ).scalars().all()
        assert [m.movement_type for m in movements] == ["receipt", "receipt"]
        assert [m.quantity_delta for m in movements] == [10, 10]
        assert [m.cost_pence for m in movements] == [3000, 5000]


@pytest.mark.asyncio
async def test_the_weighted_average_rounds_half_up() -> None:
    async with _ledger() as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-2", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 1, 100, bank_account_code=BANK_ACCOUNT_CODE
        )
        await InventoryService.receive_stock(
            db, created.id, 1, 101, bank_account_code=BANK_ACCOUNT_CODE
        )

        item = await InventoryService.get_item(db, created.id)

        # (100 + 101) / 2 = 100.5 -> 101, not a truncated 100.
        assert item.unit_cost_pence == 101


# ---------------------------------------------------------------------------
# Issuing a sale
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue_decrements_stock_and_writes_one_sale_movement() -> None:
    async with _ledger() as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-3", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 10, 250, bank_account_code=BANK_ACCOUNT_CODE
        )
        line = _sale_line(created.id, quantity=3, cost=750)

        await InventoryService.issue_for_sale(db, line)

        item = await InventoryService.get_item(db, created.id)
        assert item.quantity_on_hand == 7
        sale = (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale"
                )
            )
        ).scalars().one()
        assert sale.quantity_delta == -3
        assert sale.cost_pence == 750
        assert sale.invoice_line_id == line.id


@pytest.mark.asyncio
async def test_insufficient_stock_is_refused_by_name() -> None:
    async with _ledger() as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-4", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 2, 100, bank_account_code=BANK_ACCOUNT_CODE
        )
        item = await InventoryService.get_item(db, created.id)

        with pytest.raises(InsufficientStockError) as planning:
            await InventoryService.plan_sale_cost(db, item, 3)
        assert planning.value.status_code == 422
        assert planning.value.error_type == "insufficient_stock"

        with pytest.raises(InsufficientStockError):
            await InventoryService.issue_for_sale(
                db, _sale_line(created.id, quantity=3, cost=300)
            )
        assert item.quantity_on_hand == 2
        assert (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale"
                )
            )
        ).scalars().all() == []


@pytest.mark.asyncio
async def test_a_line_issues_exactly_once() -> None:
    async with _ledger() as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-5", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 10, 400, bank_account_code=BANK_ACCOUNT_CODE
        )
        line = _sale_line(created.id, quantity=4, cost=1600)

        await InventoryService.issue_for_sale(db, line)
        with pytest.raises(StockAlreadyIssuedError):
            await InventoryService.issue_for_sale(db, line)

        item = await InventoryService.get_item(db, created.id)
        assert item.quantity_on_hand == 6  # decremented once, not twice
        sales = (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale"
                )
            )
        ).scalars().all()
        assert len(sales) == 1


# ---------------------------------------------------------------------------
# Entity scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_another_entitys_item_is_a_404() -> None:
    entity_a, entity_b = uuid.uuid4(), uuid.uuid4()
    async with _ledger(entity_a) as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="A-1", name="A's widget")
        )
        assert created.entity_id == entity_a

        with entity_scope(entity_b):
            with pytest.raises(InventoryItemNotFoundError) as refusal:
                await InventoryService.get_item(db, created.id)
        assert refusal.value.status_code == 404
        assert refusal.value.error_type == "inventory_item_not_found"


# ---------------------------------------------------------------------------
# Whole-invoice returns
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restore_returns_units_and_value_once() -> None:
    async with _ledger() as db:
        created = await InventoryService.create_item(
            db, InventoryItemCreate(sku="W-6", name="Widget")
        )
        await InventoryService.receive_stock(
            db, created.id, 10, 200, bank_account_code=BANK_ACCOUNT_CODE
        )
        line = _sale_line(created.id, quantity=4, cost=800)
        await InventoryService.issue_for_sale(db, line)

        invoice = _invoice(line)
        restored = await InventoryService.restore_for_invoice(db, invoice)
        assert restored == 1

        item = await InventoryService.get_item(db, created.id)
        assert item.quantity_on_hand == 10
        assert item.unit_cost_pence == 200
        returns = (
            await db.execute(
                select(StockMovement).where(
                    StockMovement.movement_type == "sale_return"
                )
            )
        ).scalars().all()
        assert len(returns) == 1
        assert returns[0].quantity_delta == 4
        assert returns[0].cost_pence == 800

        # A retried whole reversal must not return the same units twice.
        assert await InventoryService.restore_for_invoice(db, invoice) == 0
        assert (await InventoryService.get_item(db, created.id)).quantity_on_hand == 10
