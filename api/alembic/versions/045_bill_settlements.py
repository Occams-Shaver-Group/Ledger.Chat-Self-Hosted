"""045_bill_settlements — the explicit payment → supplier-bill allocation.

Revision ID: 045
Revises: 044 (fx_revaluations)
Create Date: 2026-11-30

F64-3b-2, Contract ``docs/loop/f64/CONTRACT-F64-3b-2.md``. A supplier bill is
a ``transactions`` row (posted, crediting AP 2000 with expense legs), so the
allocation names a transaction on both sides: which bill journal was cleared,
which payment journal moved the cash, how much base cash was paid, the base
AP the bill carried, and the realised exchange difference
(``ap_base − amount_base``; >0 gain, <0 loss).

Additive: the table is new and empty; no existing row changes meaning. The
cash-basis view uses the allocation to pin a payment to its bill instead of
matching by contact and amount, which a foreign settlement would break.

Downgrade drops the table; nothing else depends on it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "045"
down_revision: Union[str, None] = "044"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bill_settlements",
        sa.Column(
            "id",
            sa.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("bill_transaction_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("payment_transaction_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "amount_base",
            sa.Integer(),
            nullable=False,
            comment="Base minor units actually paid (the bank's fact)",
        ),
        sa.Column(
            "ap_base",
            sa.Integer(),
            nullable=False,
            comment="Base AP the bill journal carried at its rate",
        ),
        sa.Column(
            "fx_difference",
            sa.Integer(),
            nullable=False,
            comment="ap_base − amount_base; >0 gain, <0 loss",
        ),
        sa.Column("settled_on", sa.Date(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["bill_transaction_id"], ["transactions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["payment_transaction_id"], ["transactions.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "bill_transaction_id",
            name="uq_bill_settlements_bill_transaction_id",
        ),
        sa.UniqueConstraint(
            "payment_transaction_id",
            name="uq_bill_settlements_payment_transaction_id",
        ),
    )
    op.create_index(
        "ix_bill_settlements_entity_id",
        "bill_settlements",
        ["entity_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bill_settlements_entity_id", table_name="bill_settlements"
    )
    op.drop_table("bill_settlements")
