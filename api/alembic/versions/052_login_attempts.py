"""052_login_attempts — counters behind the login throttle.

Revision ID: 052
Revises: 051 (Mode A void-source reuse)
Create Date: 2026-12-06

Kolega finding of 2026-12-06 (CWE-307): ``POST /api/v1/auth/login`` ran a
bcrypt verification for every request with no counter, so an internet-facing
deployment allowed unlimited password guessing — and CPU exhaustion — against
a financial system.

One row per attempt, written before the password is checked. The throttle
counts rows per hashed email and per hashed caller bucket; a successful login
is the boundary that resets the account's window. Only HMAC-SHA256 digests are
stored, never an address.

Downgrade drops the table; the limit simply stops existing, which is exactly
the pre-052 behaviour.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "052"
down_revision: Union[str, None] = "051"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the attempt log and the two indexes the throttle reads."""
    op.create_table(
        "login_attempts",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "email_hash",
            sa.String(length=64),
            nullable=False,
            comment="HMAC-SHA256 of the normalised email; no plaintext",
        ),
        sa.Column(
            "ip_hash",
            sa.String(length=64),
            nullable=True,
            comment="HMAC-SHA256 of the client bucket; NULL when unknown",
        ),
        sa.Column(
            "succeeded",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
            comment="True once the credentials were accepted",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )
    op.create_index(
        "ix_login_attempts_email_created",
        "login_attempts",
        ["email_hash", "created_at"],
    )
    op.create_index(
        "ix_login_attempts_ip_created",
        "login_attempts",
        ["ip_hash", "created_at"],
    )
    op.create_index(
        "ix_login_attempts_created",
        "login_attempts",
        ["created_at"],
    )


def downgrade() -> None:
    """Drop the attempt log; the throttle has no storage and does not run."""
    op.drop_table("login_attempts")
