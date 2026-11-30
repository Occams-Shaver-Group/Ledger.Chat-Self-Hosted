"""044_fx_revaluations — period-end revaluation of foreign receivables.

Revision ID: 044
Revises: 043 (the settlement allocation)
Create Date: 2026-11-30

F64-3c, Contract ``docs/loop/f64/CONTRACT-F64-3c.md``. One row per open
foreign invoice per period end: the closing rate the caller supplied, the
base AR the journal carried at the invoice-date rate, the document gross at
the closing rate, the unrealised difference, and both journals (the
period-end revaluation and its day-one reversal).

Additive: the table is new and empty. Downgrade drops it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "044"
down_revision: Union[str, None] = "043"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "fx_revaluations",
        sa.Column(
            "id",
            sa.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("invoice_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column(
            "closing_rate_e8",
            sa.BigInteger(),
            nullable=False,
            comment="Base minor per document minor × 1e8 (caller's closing rate)",
        ),
        sa.Column(
            "carrying_base",
            sa.Integer(),
            nullable=False,
            comment="AR the journal carried at the invoice-date rate",
        ),
        sa.Column(
            "revalued_base",
            sa.Integer(),
            nullable=False,
            comment="The document gross at the closing rate",
        ),
        sa.Column(
            "fx_difference",
            sa.Integer(),
            nullable=False,
            comment="revalued_base − carrying_base; >0 gain, <0 loss",
        ),
        sa.Column(
            "revaluation_transaction_id", sa.UUID(as_uuid=True), nullable=False
        ),
        sa.Column(
            "reversal_transaction_id", sa.UUID(as_uuid=True), nullable=False
        ),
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
            ["entity_id"], ["entities.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["revaluation_transaction_id"],
            ["transactions.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["reversal_transaction_id"],
            ["transactions.id"],
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "invoice_id",
            "period_end",
            name="uq_fx_revaluations_invoice_period",
        ),
        sa.UniqueConstraint(
            "revaluation_transaction_id",
            name="uq_fx_revaluations_revaluation_transaction",
        ),
        sa.UniqueConstraint(
            "reversal_transaction_id",
            name="uq_fx_revaluations_reversal_transaction",
        ),
    )
    op.create_index(
        "ix_fx_revaluations_entity_period",
        "fx_revaluations",
        ["entity_id", "period_end"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_fx_revaluations_entity_period", table_name="fx_revaluations"
    )
    op.drop_table("fx_revaluations")
