"""060_stock_ledger — inventory items, stock movements and per-line COGS (point 6).

Revision ID: 060
Revises: 059 (per-leg posting asset)
Create Date: 2026-12-03

A sale of stocked goods now relieves stock and recognises cost of sales in
the same journal as its revenue.  The prerequisite is a real stock ledger:
``inventory_items`` (what is on the shelf, at what weighted-average cost, and
which two accounts it posts to) and ``stock_movements`` (every receipt, sale,
return and adjustment).

WHY ITEMS CARRY THEIR OWN ACCOUNT CODES
---------------------------------------
``1200`` is Stock in most shipped templates, but ``property_landlord_vat.json``
uses it for **Deposits Held**.  The two codes are columns on the item, defaulted
to 1200/5000; the posting builder resolves each against the entity's COA and
checks the account's class, so a chart where the code means something else
cannot silently relieve the wrong account.

WHY ``invoice_line_id`` IS UNIQUE AND ``ON DELETE SET NULL``
------------------------------------------------------------
UNIQUE is the exactly-once key: approval may be retried after a refused journal
or a lost response, and two issue attempts must not both write a movement for
one line.  The movement is written in the same database transaction as the
journal posting, so a rollback removes both.  SET NULL, not CASCADE/RESTRICT:
rejecting a draft deletes its lines, and a stock fact must survive its
document's deletion (the quantity and cost stay).

WHY THE INVOICE LINE COLUMNS ARE NULLABLE
-----------------------------------------
A service line has no stock and no cost; NULL is that fact and is also what
every pre-existing line means.  No backfill, because there is nothing true to
backfill with.

Downgrade drops the two line columns and the two tables.  It refuses no data:
neither table existed before this revision.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "060"
down_revision: Union[str, None] = "059"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MOVEMENT_TYPES: tuple[str, ...] = ("receipt", "sale", "sale_return", "adjustment")
_MOVEMENT_CHECK = "movement_type IN (" + ", ".join(
    f"'{kind}'" for kind in MOVEMENT_TYPES
) + ")"


def _uuid() -> postgresql.UUID:
    return postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    """Create the stock ledger and the two invoice-line columns."""
    op.create_table(
        "inventory_items",
        sa.Column(
            "id",
            _uuid(),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "entity_id",
            _uuid(),
            sa.ForeignKey("entities.id", ondelete="SET NULL"),
            nullable=True,
            comment="Owning accounting entity; NULL = legacy/global scope",
        ),
        sa.Column(
            "sku",
            sa.String(length=64),
            nullable=False,
            comment="Stock-keeping unit, unique within the entity",
        ),
        sa.Column(
            "name",
            sa.String(length=255),
            nullable=False,
            comment="Human-readable product name",
        ),
        sa.Column(
            "quantity_on_hand",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Whole units currently on the shelf (never negative)",
        ),
        sa.Column(
            "unit_cost_pence",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Weighted-average unit cost in pence (integer, round half up)",
        ),
        sa.Column(
            "inventory_account_code",
            sa.String(length=10),
            nullable=False,
            server_default=sa.text("'1200'"),
            comment=(
                "COA code of the stock asset account this item credits on "
                "sale; class-checked as Asset/CurrentAsset at posting"
            ),
        ),
        sa.Column(
            "cogs_account_code",
            sa.String(length=10),
            nullable=False,
            server_default=sa.text("'5000'"),
            comment=(
                "COA code of the cost-of-sales account this item debits on "
                "sale; class-checked as Expense/DirectCost at posting"
            ),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "created_by",
            _uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            comment="User who created this row; NULL = no actor",
        ),
        sa.CheckConstraint(
            "quantity_on_hand >= 0",
            name="ck_inventory_items_quantity_non_negative",
        ),
        sa.CheckConstraint(
            "unit_cost_pence >= 0",
            name="ck_inventory_items_unit_cost_non_negative",
        ),
    )
    op.create_index(
        "ix_inventory_items_entity_id", "inventory_items", ["entity_id"]
    )
    op.create_index(
        "ix_inventory_items_created_by", "inventory_items", ["created_by"]
    )
    # The SKU is unique per entity, and a legacy (NULL-scope) SKU is still
    # unique within that one book. A plain UNIQUE (entity_id, sku) would not
    # do it: Postgres treats NULLs as distinct, so two legacy items could
    # share a SKU. Two partial indexes are the accounts pattern (017).
    op.create_index(
        "uq_inventory_items_entity_sku",
        "inventory_items",
        ["entity_id", "sku"],
        unique=True,
        postgresql_where=sa.text("entity_id IS NOT NULL"),
    )
    op.create_index(
        "uq_inventory_items_legacy_sku",
        "inventory_items",
        ["sku"],
        unique=True,
        postgresql_where=sa.text("entity_id IS NULL"),
    )

    op.create_table(
        "stock_movements",
        sa.Column(
            "id",
            _uuid(),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "entity_id",
            _uuid(),
            sa.ForeignKey("entities.id", ondelete="SET NULL"),
            nullable=True,
            comment="Owning accounting entity; NULL = legacy/global scope",
        ),
        sa.Column(
            "item_id",
            _uuid(),
            sa.ForeignKey("inventory_items.id", ondelete="RESTRICT"),
            nullable=False,
            comment="The item moved; RESTRICT keeps the ledger over its item",
        ),
        sa.Column(
            "quantity_delta",
            sa.Integer(),
            nullable=False,
            comment="Signed units: positive receipt/return, negative sale",
        ),
        sa.Column(
            "cost_pence",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Total cost of this movement in pence (>= 0)",
        ),
        sa.Column(
            "movement_type",
            sa.String(length=20),
            nullable=False,
            comment="One of: " + ", ".join(MOVEMENT_TYPES),
        ),
        sa.Column(
            "invoice_line_id",
            _uuid(),
            sa.ForeignKey("invoice_lines.id", ondelete="SET NULL"),
            nullable=True,
            comment=(
                "The invoice line this movement issues stock to "
                "(UNIQUE = exactly-once issuance); NULL for receipts, "
                "returns and adjustments"
            ),
        ),
        sa.Column(
            "note",
            sa.Text(),
            nullable=True,
            comment="Free-text reason; a stock return carries its invoice marker",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "created_by",
            _uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            comment="User who created this row; NULL = no actor",
        ),
        sa.CheckConstraint(
            "quantity_delta <> 0", name="ck_stock_movements_quantity_non_zero"
        ),
        sa.CheckConstraint(
            "cost_pence >= 0", name="ck_stock_movements_cost_non_negative"
        ),
        sa.CheckConstraint(_MOVEMENT_CHECK, name="ck_stock_movements_type"),
        sa.UniqueConstraint(
            "invoice_line_id", name="uq_stock_movements_invoice_line_id"
        ),
    )
    op.create_index(
        "ix_stock_movements_entity_id", "stock_movements", ["entity_id"]
    )
    op.create_index(
        "ix_stock_movements_item_id", "stock_movements", ["item_id"]
    )
    op.create_index(
        "ix_stock_movements_created_by", "stock_movements", ["created_by"]
    )

    op.add_column(
        "invoice_lines",
        sa.Column(
            "inventory_item_id",
            _uuid(),
            nullable=True,
            comment=(
                "The stocked item this line sells; NULL = a service line "
                "with no stock behind it"
            ),
        ),
    )
    op.create_index(
        "ix_invoice_lines_inventory_item_id",
        "invoice_lines",
        ["inventory_item_id"],
    )
    op.create_foreign_key(
        "fk_invoice_lines_inventory_item_id_inventory_items",
        "invoice_lines",
        "inventory_items",
        ["inventory_item_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.add_column(
        "invoice_lines",
        sa.Column(
            "cost_pence",
            sa.Integer(),
            nullable=True,
            comment=(
                "Cost of goods for this line, computed at draft creation "
                "from the item's weighted average; NULL = not a stocked line"
            ),
        ),
    )
    op.create_check_constraint(
        "ck_invoice_lines_cost_non_negative",
        "invoice_lines",
        "cost_pence IS NULL OR cost_pence >= 0",
    )


def downgrade() -> None:
    """Drop the per-line COGS columns and the two stock tables."""
    op.drop_constraint(
        "ck_invoice_lines_cost_non_negative",
        "invoice_lines",
        type_="check",
    )
    op.drop_column("invoice_lines", "cost_pence")
    op.drop_constraint(
        "fk_invoice_lines_inventory_item_id_inventory_items",
        "invoice_lines",
        type_="foreignkey",
    )
    op.drop_index(
        "ix_invoice_lines_inventory_item_id", table_name="invoice_lines"
    )
    op.drop_column("invoice_lines", "inventory_item_id")

    op.drop_index("ix_stock_movements_created_by", table_name="stock_movements")
    op.drop_index("ix_stock_movements_item_id", table_name="stock_movements")
    op.drop_index("ix_stock_movements_entity_id", table_name="stock_movements")
    op.drop_table("stock_movements")
    op.drop_index("ix_inventory_items_created_by", table_name="inventory_items")
    op.drop_index("ix_inventory_items_entity_id", table_name="inventory_items")
    op.drop_table("inventory_items")
