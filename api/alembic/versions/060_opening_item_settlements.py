"""060_opening_item_settlements — settle an opening AR/AP item with cash.

Revision ID: 060
Revises: 059 (migration reversed_by)

A migrated opening AR/AP item carries an ``outstanding_minor`` balance and
used to have no settlement path: the ageing report showed it forever and the
AR/AP control kept a balance only a manual journal could clear. This table is
the record of each receipt/payment against an item: the balanced journal that
moved the cash, the base amount it cleared and the date it moved.

``transaction_id`` is unique — one journal settles one item once — so a
retried request finds the settlement it already posted rather than posting
and decrementing a second time. ``(opening_item_id, settled_on)`` is the
index the item's history reads through.

Additive: no existing row changes meaning. Downgrade drops the index and the
table.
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


def upgrade() -> None:
    """Create the opening-item settlement table."""
    op.create_table(
        "opening_item_settlements",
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
            comment="Owning accounting entity (the opening item's entity)",
        ),
        sa.Column(
            "opening_item_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="The opening item this cash movement clears",
        ),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="The balanced journal that moved the cash",
        ),
        sa.Column(
            "amount_minor",
            sa.Integer(),
            nullable=False,
            comment="Base-currency cash settled by this journal (pence)",
        ),
        sa.Column(
            "settled_on",
            sa.Date(),
            nullable=False,
            comment="Date the cash moved (the settlement date)",
        ),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment=(
                "Authenticated user who recorded the settlement; NULL only "
                "if the user row is later deleted"
            ),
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
            ["opening_item_id"],
            ["opening_items.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transaction_id"],
            ["transactions.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "transaction_id",
            name="uq_opening_item_settlements_transaction_id",
        ),
        sa.CheckConstraint(
            "amount_minor > 0",
            name="ck_opening_item_settlements_amount_positive",
        ),
    )
    op.create_index(
        "ix_opening_item_settlements_item_settled_on",
        "opening_item_settlements",
        ["opening_item_id", "settled_on"],
    )


def downgrade() -> None:
    """Drop the settlement history."""
    op.drop_index(
        "ix_opening_item_settlements_item_settled_on",
        table_name="opening_item_settlements",
    )
    op.drop_table("opening_item_settlements")
