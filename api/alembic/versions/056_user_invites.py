"""056_user_invites — one-use, expiring invitations to join the tenant (T5b).

Revision ID: 056
Revises: 055 (actor attribution)
Create Date: 2026-12-02

Contract: ``docs/contracts/T5b-invites.md``.

An owner can add a bookkeeper, accountant or viewer without sharing a
password.  The link is a bearer credential that creates an account, so:

* the raw token is never stored — ``token_sha256`` holds its SHA-256 hex digest
  and nothing in this table can be turned back into a working invitation;
* the token is single-use — ``accepted_at`` is set in the same transaction that
  creates the user, and a second accept fails;
* it expires (``expires_at``, ``INVITE_TTL_DAYS`` = 7 by default) and can be
  revoked (``revoked_at``).

The unique index on ``token_sha256`` is the lookup key for accept and stops two
invites storing the same digest.  The index on ``email`` serves the
"already invited?" lookup and the listing ordered by address.  Both
``created_by`` and ``accepted_user_id`` are ``ON DELETE SET NULL``: the invite
history outlives the account it names, which is why ``users`` deletion does not
cascade here.

Additive: the table is new and empty; no existing row changes meaning.

Downgrade drops the table and its indexes; nothing else depends on it.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "056"
down_revision: Union[str, None] = "055"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

VALID_ROLES: tuple[str, ...] = ("owner", "admin", "bookkeeper", "accountant", "viewer")

_ROLE_CHECK = "role IN (" + ", ".join(f"'{role}'" for role in VALID_ROLES) + ")"


def upgrade() -> None:
    """Create the invitation table and its two indexes."""
    op.create_table(
        "user_invites",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            primary_key=True,
        ),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column(
            "token_sha256",
            sa.String(length=64),
            nullable=False,
            comment="sha256 hex of the raw token; the plaintext is never stored",
        ),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("accepted_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(_ROLE_CHECK, name="ck_user_invites_role"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["accepted_user_id"], ["users.id"], ondelete="SET NULL"),
    )
    op.create_index("ix_user_invites_email", "user_invites", ["email"])
    op.create_index(
        "ix_user_invites_token_sha256",
        "user_invites",
        ["token_sha256"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_user_invites_token_sha256", table_name="user_invites")
    op.drop_index("ix_user_invites_email", table_name="user_invites")
    op.drop_table("user_invites")
