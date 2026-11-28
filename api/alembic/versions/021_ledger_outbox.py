"""021_ledger_outbox — durable Formance mirror queue (Finding 17).

Revision ID: 021
Revises: 020
Create Date: 2026-11-28

A transaction is committed to Postgres before its Formance mirror is
attempted; a failed mirror used to be logged and dropped, so the ledger
silently diverged and the posting could never be retried (the row is no
longer a draft). ``ledger_outbox`` stores the exact create request so a
replay can finish the job — one row per transaction (unique), with
attempt count, backoff gate and last error.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "021"
down_revision: Union[str, None] = "020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the outbox table and its lookup indexes."""
    op.create_table(
        "ledger_outbox",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "transaction_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="The Postgres transaction this mirror belongs to",
        ),
        sa.Column(
            "ledger",
            sa.String(length=64),
            nullable=False,
            comment="Formance ledger name the mirror targets",
        ),
        sa.Column(
            "reference",
            sa.String(length=64),
            nullable=True,
            comment="Formance reference (the journal reference)",
        ),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            comment="The exact create_transaction payload to replay",
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'pending'"),
            nullable=False,
            comment="pending | sent | failed",
        ),
        sa.Column(
            "attempts",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
            comment="How many delivery attempts have been made",
        ),
        sa.Column(
            "last_error",
            sa.Text(),
            nullable=True,
            comment="The last delivery error (truncated)",
        ),
        sa.Column(
            "next_attempt_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="Backoff gate: do not retry before this instant",
        ),
        sa.Column(
            "sent_at",
            sa.DateTime(timezone=True),
            nullable=True,
            comment="When the mirror was finally accepted by Formance",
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
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "transaction_id", name="uq_ledger_outbox_transaction_id"
        ),
    )
    op.create_index("ix_ledger_outbox_status", "ledger_outbox", ["status"])
    op.create_index(
        "ix_ledger_outbox_next_attempt_at", "ledger_outbox", ["next_attempt_at"]
    )


def downgrade() -> None:
    """Drop the outbox (undelivered mirrors are lost)."""
    op.drop_index("ix_ledger_outbox_next_attempt_at", table_name="ledger_outbox")
    op.drop_index("ix_ledger_outbox_status", table_name="ledger_outbox")
    op.drop_table("ledger_outbox")
