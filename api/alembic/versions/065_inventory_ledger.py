"""065_inventory_ledger — inventory item ledger, movements and COGS postings.

Revision ID: 065
Revises: 064 (CMIF import staging + migration_mode)

Contract F2 (D8 engine): add the inventory item ledger.  ``inventory_items``
holds one row per SKU per entity (quantity, integer-minor-unit value and the
GL posting accounts); ``inventory_movements`` is the append-only receipt/issue
history, each row linked to the balanced journal that posted it.

Additive: no existing row changes meaning.  Downgrade drops
``inventory_movements`` (and its indexes) first, then ``inventory_items``
(and its indexes).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "065"
down_revision: Union[str, None] = "064"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VALID_MOVEMENT_KINDS = ("receipt", "issue")


def upgrade() -> None:
    """Create the inventory_items and inventory_movements tables."""
    op.create_table(
        "inventory_items",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Owning accounting entity",
        ),
        sa.Column(
            "sku",
            sa.String(length=64),
            nullable=False,
            comment="Stock-keeping unit code, stored trimmed as supplied",
        ),
        sa.Column(
            "name",
            sa.String(length=255),
            nullable=False,
            comment="Human-readable item name",
        ),
        sa.Column(
            "quantity_on_hand",
            sa.Numeric(18, 4),
            server_default=sa.text("0"),
            nullable=False,
            comment="Quantity currently on hand (never negative)",
        ),
        sa.Column(
            "value_on_hand_minor",
            sa.BigInteger(),
            server_default=sa.text("0"),
            nullable=False,
            comment="Value of stock on hand in base minor units (never negative)",
        ),
        sa.Column(
            "inventory_account_code",
            sa.String(length=10),
            server_default=sa.text("'1200'"),
            nullable=False,
            comment="COA code of the inventory asset account (default 1200)",
        ),
        sa.Column(
            "cogs_account_code",
            sa.String(length=10),
            server_default=sa.text("'5000'"),
            nullable=False,
            comment="COA code of the cost-of-sales account (default 5000)",
        ),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
            comment="Soft-delete flag",
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="User who created the item",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "entity_id",
            "sku",
            name="uq_inventory_items_entity_sku",
        ),
        sa.CheckConstraint(
            "quantity_on_hand >= 0",
            name="ck_inventory_items_quantity_non_negative",
        ),
        sa.CheckConstraint(
            "value_on_hand_minor >= 0",
            name="ck_inventory_items_value_non_negative",
        ),
    )
    op.create_index(
        "ix_inventory_items_entity_id",
        "inventory_items",
        ["entity_id"],
    )

    op.create_table(
        "inventory_movements",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Owning accounting entity",
        ),
        sa.Column(
            "item_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="The inventory item this movement belongs to",
        ),
        sa.Column(
            "kind",
            sa.String(length=16),
            nullable=False,
            comment="Movement kind: receipt | issue",
        ),
        sa.Column(
            "quantity",
            sa.Numeric(18, 4),
            nullable=False,
            comment="Quantity moved (always > 0)",
        ),
        sa.Column(
            "unit_cost_minor",
            sa.BigInteger(),
            nullable=False,
            comment=(
                "Receipt: supplied per-unit cost; issue: rounded average "
                "cost used"
            ),
        ),
        sa.Column(
            "value_minor",
            sa.BigInteger(),
            nullable=False,
            comment="Value moved in base minor units (always > 0)",
        ),
        sa.Column(
            "quantity_after",
            sa.Numeric(18, 4),
            nullable=False,
            comment="Item quantity on hand after the movement",
        ),
        sa.Column(
            "value_after_minor",
            sa.BigInteger(),
            nullable=False,
            comment="Item value on hand after the movement (minor units)",
        ),
        sa.Column(
            "movement_date",
            sa.Date(),
            nullable=False,
            comment=(
                "Business date of the movement (journal effective date)"
            ),
        ),
        sa.Column(
            "offset_account_code",
            sa.String(length=10),
            nullable=True,
            comment=(
                "Receipt: credit account; issue: the COGS account used"
            ),
        ),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="The posted balanced journal this movement created",
        ),
        sa.Column(
            "idempotency_key",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Client-supplied UUID making the movement safe to retry",
        ),
        sa.Column(
            "memo",
            sa.String(length=255),
            nullable=True,
            comment="Optional movement narrative",
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="User who recorded the movement",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["item_id"], ["inventory_items.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"], ["transactions.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "entity_id",
            "idempotency_key",
            name="uq_inventory_movements_entity_idempotency",
        ),
        sa.CheckConstraint(
            (
                "kind = ANY(ARRAY["
                + ", ".join(repr(k) for k in VALID_MOVEMENT_KINDS)
                + "])"
            ),
            name="ck_inventory_movements_kind",
        ),
        sa.CheckConstraint(
            "quantity > 0",
            name="ck_inventory_movements_quantity_positive",
        ),
        sa.CheckConstraint(
            "value_minor > 0",
            name="ck_inventory_movements_value_positive",
        ),
    )
    op.create_index(
        "ix_inventory_movements_item_id",
        "inventory_movements",
        ["item_id"],
    )
    op.create_index(
        "ix_inventory_movements_entity_id",
        "inventory_movements",
        ["entity_id"],
    )
    op.create_index(
        "ix_inventory_movements_movement_date",
        "inventory_movements",
        ["movement_date"],
    )


def downgrade() -> None:
    """Drop the inventory movement indexes and table, then items."""
    op.drop_index(
        "ix_inventory_movements_movement_date",
        table_name="inventory_movements",
    )
    op.drop_index(
        "ix_inventory_movements_entity_id",
        table_name="inventory_movements",
    )
    op.drop_index(
        "ix_inventory_movements_item_id",
        table_name="inventory_movements",
    )
    op.drop_table("inventory_movements")

    op.drop_index(
        "ix_inventory_items_entity_id",
        table_name="inventory_items",
    )
    op.drop_table("inventory_items")
