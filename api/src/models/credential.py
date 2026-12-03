"""SQLAlchemy models for the integration credential vault (CONTRACT-KEYS-1).

WHY THE ID IS ASSIGNED IN PYTHON
--------------------------------
The AES-GCM associated data binds the ciphertext to the credential's id,
provider, scope and owner.  That binding must exist *before* the row is
inserted, so the id cannot be a database default.

WHY REVOCATION IS SOFT
----------------------
``status='revoked'`` keeps the row for the audit trail and lets a replacement
credential reuse the same ``name``: the partial unique indexes only cover
``status='active'`` rows.  Rotating a compromised key is therefore
"revoke + create", not "update in place" — both are audited.

WHAT A ROW MAY NEVER SAY
------------------------
``ciphertext`` is the only place a secret exists at rest; ``nonce``,
``key_version`` and ``fingerprint`` are the rest of the envelope.  Nothing in
this module logs, prints or reprs any of them, and the audit table carries
field *names* only.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    LargeBinary,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.config.database import Base

VALID_SCOPE_TYPES = ("user", "entity")
VALID_CREDENTIAL_STATUSES = ("active", "revoked")
VALID_AUDIT_ACTIONS = ("created", "rotated", "revoked")

_SCOPE_CHECK = "scope_type IN (" + ", ".join(f"'{s}'" for s in VALID_SCOPE_TYPES) + ")"
_STATUS_CHECK = "status IN (" + ", ".join(f"'{s}'" for s in VALID_CREDENTIAL_STATUSES) + ")"
_ACTION_CHECK = "action IN (" + ", ".join(f"'{a}'" for a in VALID_AUDIT_ACTIONS) + ")"

#: Exactly one owner column is populated, and it must agree with the scope.
#: Written as one portable CHECK so PostgreSQL and the SQLite test schema
#: enforce the same invariant.
_OWNER_CHECK = (
    "(scope_type = 'user' AND user_id IS NOT NULL AND entity_id IS NULL) OR "
    "(scope_type = 'entity' AND entity_id IS NOT NULL AND user_id IS NULL)"
)

_USER_ACTIVE = "scope_type = 'user' AND status = 'active'"
_ENTITY_ACTIVE = "scope_type = 'entity' AND status = 'active'"


class IntegrationCredential(Base):
    """One encrypted credential for a provider, owned by a user or an entity.

    There is no endpoint that returns ``fields``; the vault only resolves a
    secret for code that is entitled to use it.
    """

    __tablename__ = "integration_credentials"
    __table_args__ = (
        CheckConstraint(_SCOPE_CHECK, name="ck_integration_credentials_scope_type"),
        CheckConstraint(_STATUS_CHECK, name="ck_integration_credentials_status"),
        CheckConstraint(_OWNER_CHECK, name="ck_integration_credentials_owner"),
        Index(
            "uq_integration_credentials_user_name",
            "provider_id",
            "user_id",
            "name",
            unique=True,
            postgresql_where=text(_USER_ACTIVE),
            sqlite_where=text(_USER_ACTIVE),
        ),
        Index(
            "uq_integration_credentials_entity_name",
            "provider_id",
            "entity_id",
            "name",
            unique=True,
            postgresql_where=text(_ENTITY_ACTIVE),
            sqlite_where=text(_ENTITY_ACTIVE),
        ),
        Index("ix_integration_credentials_user_provider", "user_id", "provider_id"),
        Index("ix_integration_credentials_entity_provider", "entity_id", "provider_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        comment="Assigned before encryption: the AAD binds the ciphertext to it",
    )
    provider_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="Catalog id, e.g. llm.deepseek",
    )
    category: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="llm|payments|ecommerce, denormalised for listing order",
    )
    scope_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="user (owner is user_id) or entity (owner is entity_id)",
    )
    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=True,
        comment="Set only for user scope",
    )
    entity_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="CASCADE"),
        nullable=True,
        comment="Set only for entity scope",
    )
    name: Mapped[str] = mapped_column(
        String(100),
        nullable=False,
        default="default",
        server_default=text("'default'"),
        comment="Lets one owner hold several credentials per provider",
    )
    ciphertext: Mapped[bytes] = mapped_column(
        LargeBinary,
        nullable=False,
        comment="AES-256-GCM output; the only secret material at rest",
    )
    nonce: Mapped[bytes] = mapped_column(
        LargeBinary(12),
        nullable=False,
        comment="Random per write; never reused",
    )
    key_version: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="Master-key id, e.g. v1; enables rotation without rewriting rows",
    )
    fingerprint: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        comment="sha256(plaintext) hex[:16]; display-only, not reversible",
    )
    field_names: Mapped[list[str]] = mapped_column(
        JSON,
        nullable=False,
        comment="Sorted names of the encrypted fields; never values",
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="active",
        server_default=text("'active'"),
        comment="active or revoked; revoked rows stay for audit",
    )
    created_by: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Actor; NULL if their account was removed",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
        # ``func.now()`` renders as ``now()`` on PostgreSQL and as
        # ``CURRENT_TIMESTAMP`` on the SQLite schema the tests build.
        onupdate=func.now(),
    )
    rotated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="When the secret material was last replaced",
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        comment="Reserved for the resolver; F1 does not write it",
    )

    def __repr__(self) -> str:
        return (
            f"<IntegrationCredential id={self.id} provider_id={self.provider_id!r} "
            f"scope_type={self.scope_type!r} name={self.name!r} status={self.status!r}>"
        )


class IntegrationCredentialAudit(Base):
    """Append-only record of credential lifecycle events.

    ``detail`` holds ``provider_id``, ``scope_type``, ``name`` and
    ``field_names`` — never a value, a fingerprint or a ciphertext.
    """

    __tablename__ = "integration_credential_audit"
    __table_args__ = (
        CheckConstraint(_ACTION_CHECK, name="ck_integration_credential_audit_action"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    credential_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("integration_credentials.id", ondelete="RESTRICT"),
        nullable=True,
        comment="Nullable so a future hard-delete migration cannot orphan the trail",
    )
    actor_user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="Actor; NULL if their account was removed",
    )
    action: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        comment="created|rotated|revoked",
    )
    provider_id: Mapped[str] = mapped_column(String(64), nullable=False)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    detail: Mapped[dict] = mapped_column(
        JSON,
        nullable=False,
        default=dict,
        comment="provider_id, scope_type, name, field_names only",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )

    def __repr__(self) -> str:
        return (
            f"<IntegrationCredentialAudit id={self.id} action={self.action!r} "
            f"provider_id={self.provider_id!r} name={self.name!r}>"
        )
