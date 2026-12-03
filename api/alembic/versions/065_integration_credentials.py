"""065_integration_credentials — encrypted-at-rest provider credentials.

Revision ID: 065
Revises: 064 (transaction mirror hub)
Create Date: 2026-12-03

Contract: ``docs/loop/admin-keys/CONTRACT-KEYS-1.md`` (F1 of the admin
credential vault).

WHY A NEW PAIR OF TABLES
------------------------
The vault stores provider secrets (LLM, payments, ecommerce) for a *user* or
for an *entity*.  There is no existing table that may hold a ciphertext, and
none may be extended to: a credential has its own ownership, uniqueness and
audit rules, and adding nullable secret columns to an accounting table would
put secret material on a path that lists it.

WHAT IS NOT IN THE DATABASE
---------------------------
The master key (``CREDENTIALS_MASTER_KEY``) is deployment configuration, not
data.  A dump of these tables therefore yields ciphertext, nonces, key ids and
display fingerprints — nothing decryptable.  ``fingerprint`` is
``sha256(plaintext)`` truncated to 16 hex chars: it answers "is this the same
key as before?" without being reversible.

WHY THE PARTIAL UNIQUE INDEXES
------------------------------
An owner may hold several credentials per provider (``name`` distinguishes
them, e.g. two Stripe stores), but only one *active* one per name.  The
predicate ``status = 'active'`` lets a revoked row stay for audit while its
replacement reuses the name — which is exactly the compromise runbook:
revoke, then create.

WHY THE OWNER CHECK
-------------------
``scope_type`` and the owning column must agree and exactly one owner column
must be set.  This makes "entity credential accidentally readable as a user
credential" a database error rather than an application bug.

DOWNGRADE
---------
Drops the audit table, then the credential table.  Additive (both tables were
empty before this revision); no existing row changes meaning.
"""

from collections.abc import Sequence
from typing import Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers
revision: str = "065"
down_revision: Union[str, None] = "064"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_USER_ACTIVE = "scope_type = 'user' AND status = 'active'"
_ENTITY_ACTIVE = "scope_type = 'entity' AND status = 'active'"


def upgrade() -> None:
    """Create the credential and audit tables with their indexes."""
    op.create_table(
        "integration_credentials",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
            comment="Assigned in Python before encryption: the AAD binds it",
        ),
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("entity_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "name",
            sa.String(length=100),
            nullable=False,
            server_default=sa.text("'default'"),
        ),
        sa.Column(
            "ciphertext",
            sa.LargeBinary,
            nullable=False,
            comment="AES-256-GCM output; the only secret material at rest",
        ),
        sa.Column(
            "nonce",
            sa.LargeBinary(length=12),
            nullable=False,
            comment="Random per write; never reused",
        ),
        sa.Column("key_version", sa.String(length=32), nullable=False),
        sa.Column("fingerprint", sa.String(length=32), nullable=False),
        sa.Column(
            "field_names",
            sa.JSON,
            nullable=False,
            comment="Sorted field names only; never values",
        ),
        sa.Column(
            "status",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'active'"),
        ),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["entity_id"], ["entities.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "scope_type IN ('user', 'entity')",
            name="ck_integration_credentials_scope_type",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'revoked')",
            name="ck_integration_credentials_status",
        ),
        sa.CheckConstraint(
            "(scope_type = 'user' AND user_id IS NOT NULL AND entity_id IS NULL) "
            "OR (scope_type = 'entity' AND entity_id IS NOT NULL AND user_id IS NULL)",
            name="ck_integration_credentials_owner",
        ),
    )
    op.create_index(
        "uq_integration_credentials_user_name",
        "integration_credentials",
        ["provider_id", "user_id", "name"],
        unique=True,
        postgresql_where=sa.text(_USER_ACTIVE),
    )
    op.create_index(
        "uq_integration_credentials_entity_name",
        "integration_credentials",
        ["provider_id", "entity_id", "name"],
        unique=True,
        postgresql_where=sa.text(_ENTITY_ACTIVE),
    )
    op.create_index(
        "ix_integration_credentials_user_provider",
        "integration_credentials",
        ["user_id", "provider_id"],
    )
    op.create_index(
        "ix_integration_credentials_entity_provider",
        "integration_credentials",
        ["entity_id", "provider_id"],
    )

    op.create_table(
        "integration_credential_audit",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "credential_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
            comment="Nullable so a future hard delete cannot orphan the trail",
        ),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("action", sa.String(length=16), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column(
            "detail",
            sa.JSON,
            nullable=False,
            comment="provider_id, scope_type, name, field_names only",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["integration_credentials.id"],
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(["actor_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.CheckConstraint(
            "action IN ('created', 'rotated', 'revoked')",
            name="ck_integration_credential_audit_action",
        ),
    )


def downgrade() -> None:
    """Drop the audit table first, then the credential table."""
    op.drop_table("integration_credential_audit")
    op.drop_table("integration_credentials")
