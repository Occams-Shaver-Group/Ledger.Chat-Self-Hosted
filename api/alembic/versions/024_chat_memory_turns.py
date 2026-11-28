"""024_chat_memory_turns — durable chat memory without an appliance.

Revision ID: 024
Revises: 023
Create Date: 2026-11-28

The free tier needs conversation memory that survives a Redis expiry without
requiring Katra or AGMT. This table is that store; a GIN index over
`to_tsvector('english', content)` gives the recall query a plan that does not
scan the table when it grows.

`user_id` is nullable for the same reason the ledger allows NULL entity scope:
rows written before authentication existed must not block the migration.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "024"
down_revision: Union[str, None] = "023"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "chat_memory_turns",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Owner of the turn; NULL only for pre-auth/legacy rows",
        ),
        sa.Column(
            "session_id",
            sa.String(length=128),
            nullable=False,
            comment="Chat session identifier",
        ),
        sa.Column(
            "role",
            sa.String(length=20),
            nullable=False,
            comment="user | assistant | system",
        ),
        sa.Column(
            "content",
            sa.Text(),
            nullable=False,
            comment="The turn's text",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_chat_memory_turns_user_id", "chat_memory_turns", ["user_id"]
    )
    op.create_index(
        "ix_chat_memory_turns_session_id", "chat_memory_turns", ["session_id"]
    )
    op.create_index(
        "ix_chat_memory_turns_user_session_created",
        "chat_memory_turns",
        ["user_id", "session_id", "created_at"],
    )
    # Recall by text, without a scan when the table grows.
    op.execute(
        "CREATE INDEX ix_chat_memory_turns_fts "
        "ON chat_memory_turns "
        "USING gin (to_tsvector('english', content))"
    )


def downgrade() -> None:
    op.drop_index(
        "ix_chat_memory_turns_fts", table_name="chat_memory_turns"
    )
    op.drop_index(
        "ix_chat_memory_turns_user_session_created",
        table_name="chat_memory_turns",
    )
    op.drop_index(
        "ix_chat_memory_turns_session_id", table_name="chat_memory_turns"
    )
    op.drop_index(
        "ix_chat_memory_turns_user_id", table_name="chat_memory_turns"
    )
    op.drop_table("chat_memory_turns")
