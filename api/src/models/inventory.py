"""Stock ledger (point 6) — inventory items and their movements.

WHY THIS EXISTS AT ALL
----------------------
A sale of stocked goods must relieve stock and recognise the cost of those
goods in the SAME journal as the revenue. The codebase had no product or
inventory model (the only ``Inventory`` was the tenancy filesystem audit), so
COGS could only ever have been a number the caller guessed at sale time.
These two tables are the minimum ledger that makes the number a fact: what was
received, at what cost, and what was issued to which invoice line.

WHY THE ITEM CARRIES BOTH ACCOUNT CODES
---------------------------------------
``1200`` and ``5000`` are Stock and Cost of Sales in most shipped templates,
but not in all: ``property_landlord_vat.json`` uses ``1200`` for **Deposits
Held**. A ledger that trusted the code alone would relieve the wrong asset
account for a landlord who sells goods. So each item stores the two codes it
posts to, defaulted to the common pair but overridable per item; the posting
builder then resolves each code against the entity's COA and refuses unless
the account's CLASS is the one that leg needs (Asset/CurrentAsset for stock,
Expense/DirectCost for cost of sales).

WHY ``invoice_lines.inventory_item_id`` IS NULLABLE
--------------------------------------------------
A service line has no stock behind it. NULL is that fact, and it is also what
every pre-existing invoice line means. ``cost_pence`` on the line likewise
stays NULL until a stocked draft computes it, and a zero-cost item is stored
as 0 (a real cost), never confused with "not stocked".

WHY ONLY A SALE IS UNIQUE PER LINE, AND WHY RETURNS CARRY THE LINE
------------------------------------------------------------------
Approval must issue stock exactly once per line even if it is retried after a
refused journal or a lost response. A partial UNIQUE index on
``(invoice_line_id) WHERE movement_type = 'sale'`` is that idempotency key:
two issue attempts cannot both write a sale, and because the movement is
written in the same database transaction as the journal posting a rollback
removes both.

A return ALSO carries ``invoice_line_id``. It must: "how many units may still
come back" is ``issued (sale) - returned (sale_return)`` per line, and without
the link a return cannot be counted against what it returns. A single UNIQUE
column could not have both, which is why the uniqueness moved to the partial
index (migration 061) instead of a note marker on the movement.

WHY ``invoice_line_id`` IS ``ON DELETE SET NULL``
-------------------------------------------------
A draft invoice can be rejected after approval issued its stock, and rejecting
deletes the row. The movement is a stock fact and must survive its document's
deletion; the FK is released, the quantity and cost stay.

WHY A RECEIPT CARRIES ``transaction_id``
----------------------------------------
A goods receipt IS the purchase document for stock (see
``InventoryService.receive_stock``): it moves the units AND posts
Dr Inventory (+ recoverable input tax) / Cr Accounts Payable or Bank in the
same transaction. ``transaction_id`` is that journal, stored on the movement
so the two facts cannot be read apart. UNIQUE is the retry backstop: one
journal can have at most one receipt movement, so a duplicated posting
cannot quietly receive the same units twice. RESTRICT because the journal is
the accounting record and must not be deleted out from under the movement.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base
from src.tenancy.attribution import AttributedMixin
from src.tenancy.scope_enforcement import EntityScoped

#: The movement types the database accepts. A value outside this tuple is
#: refused by ``ck_stock_movements_type``, not only by the service.
MOVEMENT_TYPES: tuple[str, ...] = ("receipt", "sale", "sale_return", "adjustment")

#: Defaults from the contract. They are DEFAULTS, not universal facts: an item
#: on a chart where 1200 means something else must store its own codes.
DEFAULT_INVENTORY_ACCOUNT_CODE = "1200"
DEFAULT_COGS_ACCOUNT_CODE = "5000"


class InventoryItem(EntityScoped, AttributedMixin, Base):
    """One stocked product: quantity on hand and its weighted-average cost.

    ``unit_cost_pence`` is the weighted average over every receipt, maintained
    by ``InventoryService.receive_stock``; it is never recomputed from sale
    lines, because a sale consumes the average rather than setting it.
    """

    __tablename__ = "inventory_items"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    sku: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Stock-keeping unit, unique within the entity",
    )
    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Human-readable product name",
    )
    quantity_on_hand: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Whole units currently on the shelf (never negative)",
    )
    unit_cost_pence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Weighted-average unit cost in pence (integer, round half up)",
    )
    inventory_account_code: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default=DEFAULT_INVENTORY_ACCOUNT_CODE,
        server_default=text(f"'{DEFAULT_INVENTORY_ACCOUNT_CODE}'"),
        comment=(
            "COA code of the stock asset account this item credits on sale; "
            "resolved and class-checked (Asset/CurrentAsset) at posting"
        ),
    )
    cogs_account_code: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default=DEFAULT_COGS_ACCOUNT_CODE,
        server_default=text(f"'{DEFAULT_COGS_ACCOUNT_CODE}'"),
        comment=(
            "COA code of the cost-of-sales account this item debits on sale; "
            "resolved and class-checked (Expense/DirectCost) at posting"
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        onupdate=datetime.utcnow,
    )

    __table_args__ = (
        # The SKU is unique per entity, and a legacy (NULL-scope) SKU is still
        # unique within that one book. A plain UNIQUE (entity_id, sku) would
        # not do it: Postgres treats NULLs as distinct, so two legacy items
        # could share a SKU. Two partial indexes are the accounts pattern.
        Index(
            "uq_inventory_items_entity_sku",
            "entity_id",
            "sku",
            unique=True,
            postgresql_where=text("entity_id IS NOT NULL"),
            sqlite_where=text("entity_id IS NOT NULL"),
        ),
        Index(
            "uq_inventory_items_legacy_sku",
            "sku",
            unique=True,
            postgresql_where=text("entity_id IS NULL"),
            sqlite_where=text("entity_id IS NULL"),
        ),
        CheckConstraint(
            "quantity_on_hand >= 0",
            name="ck_inventory_items_quantity_non_negative",
        ),
        CheckConstraint(
            "unit_cost_pence >= 0",
            name="ck_inventory_items_unit_cost_non_negative",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<InventoryItem(id={self.id}, sku={self.sku!r}, "
            f"on_hand={self.quantity_on_hand})>"
        )


class StockMovement(EntityScoped, AttributedMixin, Base):
    """One stock fact: a receipt, a sale, a sale return or an adjustment.

    ``quantity_delta`` is signed and non-zero; ``cost_pence`` is the TOTAL
    cost of the movement (unit cost is derived from it when needed), so a
    movement is a value fact as well as a quantity fact. A sale carries the
    invoice line's stored ``cost_pence``, which is what makes the later
    stock return exact even if the item's average has moved on. A RECEIPT
    also carries ``transaction_id``: the purchase journal it posted.
    """

    __tablename__ = "stock_movements"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inventory_items.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
        comment="The item moved; RESTRICT keeps the ledger over its item",
    )
    quantity_delta: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Signed units: positive receipt/return, negative sale",
    )
    cost_pence: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Total cost of this movement in pence (>= 0)",
    )
    movement_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        comment=f"One of: {', '.join(MOVEMENT_TYPES)}",
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="RESTRICT"),
        nullable=True,
        unique=True,
        comment=(
            "The journal this RECEIPT posted (Dr stock / input tax, Cr AP or "
            "bank); NULL for sales and returns, whose journal is the "
            "invoice's. UNIQUE: one journal may back at most one receipt, so "
            "a retried posting cannot receive the same units twice"
        ),
    )
    invoice_line_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("invoice_lines.id", ondelete="SET NULL"),
        nullable=True,
        comment=(
            "The invoice line this movement issues to or returns from; NULL "
            "for receipts and adjustments. A SALE is unique per line (the "
            "partial unique index below is the exactly-once key); a return "
            "also carries it, which is what makes the returnable quantity "
            "issued minus returned"
        ),
    )
    note: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
        comment=(
            "Free-text reason; a return names the invoice it came back from, "
            "but the arithmetic (not the text) is the idempotency key"
        ),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        # Point 7 — exactly-once issuance is now a partial UNIQUE: the line
        # may hold one SALE, but any number of returns (a partial credit and
        # then a closing one). Postgres and SQLite both enforce it.
        Index(
            "uq_stock_movements_sale_invoice_line",
            "invoice_line_id",
            unique=True,
            postgresql_where=text("movement_type = 'sale'"),
            sqlite_where=text("movement_type = 'sale'"),
        ),
        Index("ix_stock_movements_invoice_line_id", "invoice_line_id"),
        CheckConstraint(
            "quantity_delta <> 0", name="ck_stock_movements_quantity_non_zero"
        ),
        CheckConstraint(
            "cost_pence >= 0", name="ck_stock_movements_cost_non_negative"
        ),
        CheckConstraint(
            "movement_type IN ("
            + ", ".join(f"'{kind}'" for kind in MOVEMENT_TYPES)
            + ")",
            name="ck_stock_movements_type",
        ),
    )

    def __repr__(self) -> str:
        return (
            f"<StockMovement(id={self.id}, item_id={self.item_id}, "
            f"delta={self.quantity_delta}, type={self.movement_type!r})>"
        )
