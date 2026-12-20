"""SQLAlchemy models for the inventory item ledger (Contract F2 / D8).

``InventoryItem`` is one stock-keeping unit owned by an accounting entity:
its quantity on hand, the integer-minor-unit value of that stock and the
GL accounts its receipts and issues post against.  ``InventoryMovement`` is
an append-only receipt or issue row recording the quantity and value that
moved, the balances after the move and the posted journal that balanced it.

All monetary values are base-currency minor units (pence); quantities are
``Numeric(18, 4)`` so fractional units are exact.  Neither stock nor value
may ever go negative — enforced by the service and by check constraints.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

VALID_MOVEMENT_KINDS = ("receipt", "issue")

DEFAULT_INVENTORY_ACCOUNT_CODE = "1200"
DEFAULT_COGS_ACCOUNT_CODE = "5000"
DEFAULT_RECEIPT_OFFSET_CODE = "2000"


def _in_clause(column: str, values: tuple[str, ...]) -> str:
    """Render the repo's ``column = ANY(ARRAY[...])`` check-constraint form."""
    return f"{column} = ANY(ARRAY[{', '.join(repr(value) for value in values)}])"


class InventoryItem(Base):
    """One stock-keeping unit with its quantity, value and posting accounts."""

    __tablename__ = "inventory_items"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity",
    )
    sku: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Stock-keeping unit code, stored trimmed as supplied",
    )
    name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="Human-readable item name",
    )
    quantity_on_hand: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        default=Decimal("0"),
        server_default=text("0"),
        comment="Quantity currently on hand (never negative)",
    )
    value_on_hand_minor: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="Value of stock on hand in base minor units (never negative)",
    )
    inventory_account_code: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default=DEFAULT_INVENTORY_ACCOUNT_CODE,
        server_default=text(f"'{DEFAULT_INVENTORY_ACCOUNT_CODE}'"),
        comment="COA code of the inventory asset account (default 1200)",
    )
    cogs_account_code: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default=DEFAULT_COGS_ACCOUNT_CODE,
        server_default=text(f"'{DEFAULT_COGS_ACCOUNT_CODE}'"),
        comment="COA code of the cost-of-sales account (default 5000)",
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
        comment="Soft-delete flag",
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="User who created the item",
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
        onupdate=datetime.now(timezone.utc),
    )

    __table_args__ = (
        UniqueConstraint(
            "entity_id",
            "sku",
            name="uq_inventory_items_entity_sku",
        ),
        CheckConstraint(
            "quantity_on_hand >= 0",
            name="ck_inventory_items_quantity_non_negative",
        ),
        CheckConstraint(
            "value_on_hand_minor >= 0",
            name="ck_inventory_items_value_non_negative",
        ),
        Index("ix_inventory_items_entity_id", "entity_id"),
    )

    def __repr__(self) -> str:
        return (
            f"<InventoryItem(id={self.id}, entity_id={self.entity_id}, "
            f"sku={self.sku!r}, qty={self.quantity_on_hand}, "
            f"value={self.value_on_hand_minor})>"
        )


class InventoryMovement(Base):
    """One receipt or issue of stock, with its posted balanced journal."""

    __tablename__ = "inventory_movements"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="RESTRICT"),
        nullable=False,
        comment="Owning accounting entity",
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("inventory_items.id", ondelete="RESTRICT"),
        nullable=False,
        comment="The inventory item this movement belongs to",
    )
    kind: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="Movement kind: receipt | issue",
    )
    quantity: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="Quantity moved (always > 0)",
    )
    unit_cost_minor: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment=(
            "Receipt: supplied per-unit cost; issue: rounded average cost used"
        ),
    )
    value_minor: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="Value moved in base minor units (always > 0)",
    )
    quantity_after: Mapped[Decimal] = mapped_column(
        Numeric(18, 4),
        nullable=False,
        comment="Item quantity on hand after the movement",
    )
    value_after_minor: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        comment="Item value on hand after the movement (minor units)",
    )
    movement_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
        comment="Business date of the movement (journal effective date)",
    )
    offset_account_code: Mapped[Optional[str]] = mapped_column(
        String(10),
        nullable=True,
        comment=(
            "Receipt: credit account; issue: the COGS account used. NULL only "
            "for rows written before the column existed"
        ),
    )
    transaction_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("transactions.id", ondelete="SET NULL"),
        nullable=True,
        comment="The posted balanced journal this movement created",
    )
    idempotency_key: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
        comment="Client-supplied UUID making the movement safe to retry",
    )
    memo: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
        comment="Optional movement narrative",
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="User who recorded the movement",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    __table_args__ = (
        UniqueConstraint(
            "entity_id",
            "idempotency_key",
            name="uq_inventory_movements_entity_idempotency",
        ),
        CheckConstraint(
            _in_clause("kind", VALID_MOVEMENT_KINDS),
            name="ck_inventory_movements_kind",
        ),
        CheckConstraint(
            "quantity > 0",
            name="ck_inventory_movements_quantity_positive",
        ),
        CheckConstraint(
            "value_minor > 0",
            name="ck_inventory_movements_value_positive",
        ),
        Index("ix_inventory_movements_item_id", "item_id"),
        Index("ix_inventory_movements_entity_id", "entity_id"),
        Index("ix_inventory_movements_movement_date", "movement_date"),
    )

    def __repr__(self) -> str:
        return (
            f"<InventoryMovement(id={self.id}, item_id={self.item_id}, "
            f"kind={self.kind!r}, qty={self.quantity}, "
            f"value={self.value_minor})>"
        )


__all__ = [
    "InventoryItem",
    "InventoryMovement",
    "VALID_MOVEMENT_KINDS",
    "DEFAULT_INVENTORY_ACCOUNT_CODE",
    "DEFAULT_COGS_ACCOUNT_CODE",
    "DEFAULT_RECEIPT_OFFSET_CODE",
]
