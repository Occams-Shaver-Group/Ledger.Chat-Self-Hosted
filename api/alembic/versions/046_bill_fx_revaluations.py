"""046_bill_fx_revaluations — period-end revaluation of foreign payables.

Revision ID: 046
Revises: 045 (bill_settlements)
Create Date: 2026-11-30

F64-3c-2, Contract ``docs/loop/f64/CONTRACT-F64-3c-2.md``. One row per open
supplier bill per period end: the AP the bill journal carried at its
bill-date rate, the document gross at the caller's closing rate, the signed
unrealised difference (``revalued_base − carrying_base``; >0 loss, <0 gain),
and the two journals of the period-end/reversal pair.

Additive: the table is new and empty; no existing row changes meaning. The
cash-basis view drops both journals (an AP revaluation loss would otherwise
classify as a bill document and its reversal as a payment).

Downgrade drops the table; nothing else depends on it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op

# revision identifiers
revision: str = "046"
down_revision: Union[str, None] = "045"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "bill_fx_revaluations",
        sa.Column(
            "id",
            sa.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("bill_transaction_id", sa.UUID(as_uuid=True), nullable=False),
        sa.Column("entity_id", sa.UUID(as_uuid=True), nullable=True),
        sa.Column("period_end", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("closing_rate_e8", sa.BigInteger(), nullable=False),
        sa.Column(
            "carrying_base",
            sa.Integer(),
            nullable=False,
            comment="AP the journal carried at the bill-date rate",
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
            comment="revalued_base − carrying_base; >0 loss, <0 gain",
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
            ["bill_transaction_id"], ["transactions.id"], ondelete="RESTRICT"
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
            "bill_transaction_id",
            "period_end",
            name="uq_bill_fx_revaluations_bill_period",
        ),
        sa.UniqueConstraint(
            "revaluation_transaction_id",
            name="uq_bill_fx_revaluations_revaluation_transaction",
        ),
        sa.UniqueConstraint(
            "reversal_transaction_id",
            name="uq_bill_fx_revaluations_reversal_transaction",
        ),
    )
    op.create_index(
        "ix_bill_fx_revaluations_entity_period",
        "bill_fx_revaluations",
        ["entity_id", "period_end"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_bill_fx_revaluations_entity_period",
        table_name="bill_fx_revaluations",
    )
    op.drop_table("bill_fx_revaluations")
