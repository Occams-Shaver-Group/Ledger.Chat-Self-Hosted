"""048_sandbox_redemptions — one row per sandbox link exchange attempt.

Revision ID: 048
Revises: 047 (entity_country_follows_jurisdiction)
Create Date: 2026-11-30

F1 of ``docs/loop/sandbox/PLAN.md``; contract
``docs/loop/sandbox/CONTRACT-F1.md``. The redeem endpoint is the only door
into the live sandbox, so every attempt leaves a row: the ones that minted a
session (``user_id`` set) and the ones that did not (``user_id`` NULL), which
is what the per-address rate limit counts.

The visitor's email is not a column. ``email_hash`` is the sha256 of the
lower-cased address, which correlates a repeat visitor and the marketing
site's ``signup_id`` without storing anything that reads back as an address.

Additive: the table is new and empty; no existing row changes meaning.

Downgrade drops the table and its three indexes; nothing else depends on it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "048"
down_revision: Union[str, None] = "047"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the redemption table and its three lookup indexes."""
    op.create_table(
        "sandbox_redemptions",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("signup_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("email_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("token_exp", sa.BigInteger(), nullable=False),
        sa.Column(
            "redeemed_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("ip_hash", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], ondelete="SET NULL"
        ),
    )
    op.create_index(
        "ix_sandbox_redemptions_redeemed_at",
        "sandbox_redemptions",
        ["redeemed_at"],
    )
    op.create_index(
        "ix_sandbox_redemptions_signup_id",
        "sandbox_redemptions",
        ["signup_id"],
    )
    op.create_index(
        "ix_sandbox_redemptions_email_hash",
        "sandbox_redemptions",
        ["email_hash"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_sandbox_redemptions_email_hash",
        table_name="sandbox_redemptions",
    )
    op.drop_index(
        "ix_sandbox_redemptions_signup_id",
        table_name="sandbox_redemptions",
    )
    op.drop_index(
        "ix_sandbox_redemptions_redeemed_at",
        table_name="sandbox_redemptions",
    )
    op.drop_table("sandbox_redemptions")
