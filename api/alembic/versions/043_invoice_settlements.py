"""043_invoice_settlements — the explicit payment → invoice allocation.

Revision ID: 043
Revises: 042 (the entity delete/name reuse)
Create Date: 2026-11-30

F64-3b, Contract ``docs/loop/f64/CONTRACT-F64-3b.md``. One row per fully
settled foreign invoice: which receipt journal moved the cash, how much base
cash arrived, the base AR the invoice journal carried, and the realised
exchange difference (``amount_base − ar_base``; >0 gain, <0 loss).

Additive: the table is new and empty; no existing row changes meaning. The
cash-basis view uses the allocation to pin a receipt to its invoice instead
of matching by contact and amount, which a foreign settlement would break.

Downgrade drops the table; nothing else depends on it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "043"
down_revision: Union[str, None] = "042"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "invoice_settlements",
        sa.Column(
            "id",
            sa.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("invoice_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("transaction_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "amount_base",
            sa.Integer(),
            nullable=False,
            comment="Base minor units actually received (the bank's fact)",
        ),
        sa.Column(
            "ar_base",
            sa.Integer(),
            nullable=False,
            comment="Base AR the invoice journal carried at its rate",
        ),
        sa.Column(
            "fx_difference",
            sa.Integer(),
            nullable=False,
            comment="amount_base − ar_base; >0 gain, <0 loss",
        ),
        sa.Column("settled_on", sa.Date(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id"], ["invoices.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"], ["transactions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "invoice_id", name="uq_invoice_settlements_invoice_id"
        ),
        sa.UniqueConstraint(
            "transaction_id", name="uq_invoice_settlements_transaction_id"
        ),
    )
    op.create_index(
        "ix_invoice_settlements_entity_id",
        "invoice_settlements",
        ["entity_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_invoice_settlements_entity_id", table_name="invoice_settlements"
    )
    op.drop_table("invoice_settlements")
