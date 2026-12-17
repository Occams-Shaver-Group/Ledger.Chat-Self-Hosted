"""063_year_end_audit — durable audit rows for close, reopen and pack builds.

Revision ID: 063
Revises: 062 (year-end close foundation)

Year-end close, reopen and pack generation need an append-only audit trail
that survives the close row and user being deleted. This migration creates
``year_end_audit_events``: one row per action (``close``, ``reopen``,
``pack_generated``) recording the entity, actor, fiscal period, pack version
and hash, reopen reason and structured details.

Additive: no existing row changes meaning. Downgrade drops the indexes and
then the table.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "063"
down_revision: Union[str, None] = "062"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VALID_AUDIT_ACTIONS = ("close", "reopen", "pack_generated")


def upgrade() -> None:
    """Create the year-end audit table, its constraint and indexes."""
    op.create_table(
        "year_end_audit_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "close_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Close this event belongs to (kept if the close is deleted)",
        ),
        sa.Column(
            "entity_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
            comment="Owning accounting entity",
        ),
        sa.Column(
            "actor_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="User who performed the action",
        ),
        sa.Column(
            "action",
            sa.String(length=32),
            nullable=False,
            comment="Audit action: close|reopen|pack_generated",
        ),
        sa.Column(
            "period_start",
            sa.Date(),
            nullable=True,
            comment="First day of the fiscal year",
        ),
        sa.Column(
            "period_end",
            sa.Date(),
            nullable=True,
            comment="Last day of the fiscal year",
        ),
        sa.Column(
            "pack_version",
            sa.Integer(),
            nullable=True,
            comment="Year-end pack version involved",
        ),
        sa.Column(
            "pack_hash",
            sa.String(length=64),
            nullable=True,
            comment="SHA-256 hex digest of the pack zip or manifest",
        ),
        sa.Column(
            "reason",
            sa.Text(),
            nullable=True,
            comment="Reason supplied for a reopen",
        ),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
            comment="Structured action details (journal ids, net profit, ...)",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["close_id"],
            ["fiscal_year_closes.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["entity_id"], ["entities.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["users.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            f"action = ANY(ARRAY[{', '.join(repr(a) for a in VALID_AUDIT_ACTIONS)}])",
            name="ck_year_end_audit_events_action",
        ),
    )
    op.create_index(
        "ix_year_end_audit_events_entity_id",
        "year_end_audit_events",
        ["entity_id"],
    )
    op.create_index(
        "ix_year_end_audit_events_close_id",
        "year_end_audit_events",
        ["close_id"],
    )
    op.create_index(
        "ix_year_end_audit_events_created_at",
        "year_end_audit_events",
        ["created_at"],
    )


def downgrade() -> None:
    """Drop the year-end audit indexes and table."""
    op.drop_index(
        "ix_year_end_audit_events_created_at",
        table_name="year_end_audit_events",
    )
    op.drop_index(
        "ix_year_end_audit_events_close_id",
        table_name="year_end_audit_events",
    )
    op.drop_index(
        "ix_year_end_audit_events_entity_id",
        table_name="year_end_audit_events",
    )
    op.drop_table("year_end_audit_events")
