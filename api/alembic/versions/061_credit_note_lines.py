"""061_credit_note_lines — name the invoice lines a credit note returns (point 7).

Revision ID: 061
Revises: 060 (stock ledger)
Create Date: 2026-12-03

A credit note could only reverse a PORTION of the money: nothing on it said
which invoice line came back, so a partial credit reversed the cost value
pro-rata and returned no quantity. ``credit_note_lines`` is that missing
fact — the invoice line, the quantity returned, the resolved net/VAT and the
EXACT stored cost of those units.

WHY THE STOCK MOVEMENT UNIQUENESS MOVES
---------------------------------------
"May this unit come back?" is ``issued (sale) - returned (sale_return)`` per
invoice line, which requires a return movement to carry ``invoice_line_id``.
A single UNIQUE column cannot hold both the sale's link and any number of
returns, so the constraint becomes a partial UNIQUE on
``(invoice_line_id) WHERE movement_type = 'sale'``: still exactly one issue
per line, and now any number of returns (a partial credit, then a closing
one). A plain index keeps the per-line return lookup cheap.

WHY THE LINE IS NOT ENTITY-SCOPED
---------------------------------
It belongs to a credit note, which is already scoped; the line has no life
of its own to scope.

Downgrade drops the table and restores the single UNIQUE. Returns cannot
keep a line link under that constraint, so their ``invoice_line_id`` is
released first (the movement, quantity and cost stay — only the link goes).
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "061"
down_revision: Union[str, None] = "060"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _uuid() -> postgresql.UUID:
    return postgresql.UUID(as_uuid=True)


def upgrade() -> None:
    """Create ``credit_note_lines`` and make the sale link partial-unique."""
    op.create_table(
        "credit_note_lines",
        sa.Column(
            "id",
            _uuid(),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column(
            "credit_note_id",
            _uuid(),
            sa.ForeignKey("credit_notes.id", ondelete="CASCADE"),
            nullable=False,
            comment="The credit note this line belongs to",
        ),
        sa.Column(
            "invoice_line_id",
            _uuid(),
            sa.ForeignKey("invoice_lines.id", ondelete="RESTRICT"),
            nullable=True,
            comment=(
                "The invoice line being returned; NULL = a goodwill line "
                "that credits value but names no invoice line"
            ),
        ),
        sa.Column(
            "item_id",
            _uuid(),
            sa.ForeignKey("inventory_items.id", ondelete="RESTRICT"),
            nullable=True,
            comment="The stocked item returned; NULL = service or goodwill",
        ),
        sa.Column(
            "description",
            sa.String(length=500),
            nullable=False,
            comment="Description printed on the credit note",
        ),
        sa.Column(
            "quantity",
            sa.Integer(),
            nullable=False,
            comment="Whole units credited by this line",
        ),
        sa.Column(
            "unit_price",
            sa.Integer(),
            nullable=False,
            comment="Unit price in document minor units",
        ),
        sa.Column(
            "vat_rate",
            sa.String(length=120),
            nullable=False,
            comment="Rate label as printed ('20%', 'exempt', a US row's label)",
        ),
        sa.Column(
            "net_pence",
            sa.Integer(),
            nullable=False,
            comment="quantity × unit_price (document minor units)",
        ),
        sa.Column(
            "vat_pence",
            sa.Integer(),
            nullable=False,
            comment="Tax for this line (document minor units, floored)",
        ),
        sa.Column(
            "cost_pence",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="Exact stored cost of the returned units",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "quantity > 0", name="ck_credit_note_lines_quantity_positive"
        ),
        sa.CheckConstraint(
            "unit_price >= 0",
            name="ck_credit_note_lines_unit_price_non_negative",
        ),
        sa.CheckConstraint(
            "net_pence >= 0", name="ck_credit_note_lines_net_non_negative"
        ),
        sa.CheckConstraint(
            "vat_pence >= 0", name="ck_credit_note_lines_vat_non_negative"
        ),
        sa.CheckConstraint(
            "cost_pence >= 0", name="ck_credit_note_lines_cost_non_negative"
        ),
    )
    op.create_index(
        "ix_credit_note_lines_credit_note_id",
        "credit_note_lines",
        ["credit_note_id"],
    )
    op.create_index(
        "ix_credit_note_lines_invoice_line_id",
        "credit_note_lines",
        ["invoice_line_id"],
    )

    # One SALE per line stays impossible to repeat; returns may now share the
    # link, because that is how "what is still returnable" is computed.
    op.drop_constraint(
        "uq_stock_movements_invoice_line_id",
        "stock_movements",
        type_="unique",
    )
    op.create_index(
        "uq_stock_movements_sale_invoice_line",
        "stock_movements",
        ["invoice_line_id"],
        unique=True,
        postgresql_where=sa.text("movement_type = 'sale'"),
    )
    op.create_index(
        "ix_stock_movements_invoice_line_id",
        "stock_movements",
        ["invoice_line_id"],
    )


def downgrade() -> None:
    """Drop the lines and restore the single-per-line UNIQUE."""
    op.drop_index(
        "ix_stock_movements_invoice_line_id", table_name="stock_movements"
    )
    op.drop_index(
        "uq_stock_movements_sale_invoice_line", table_name="stock_movements"
    )
    # The old UNIQUE cannot hold a return's link; release it (the movement
    # itself — its quantity and cost — is untouched).
    op.execute(
        "UPDATE stock_movements SET invoice_line_id = NULL "
        "WHERE movement_type = 'sale_return'"
    )
    op.create_unique_constraint(
        "uq_stock_movements_invoice_line_id",
        "stock_movements",
        ["invoice_line_id"],
    )

    op.drop_index(
        "ix_credit_note_lines_invoice_line_id", table_name="credit_note_lines"
    )
    op.drop_index(
        "ix_credit_note_lines_credit_note_id", table_name="credit_note_lines"
    )
    op.drop_table("credit_note_lines")
