"""Credential lifecycle and resolution over the encrypted store (CONTRACT-KEYS-1).

WHAT THIS MODULE GUARANTEES
---------------------------
* **Ownership is part of the query.**  ``list``, ``rotate``, ``revoke`` and
  ``resolve`` all constrain the owner column, so another user's or entity's
  id is indistinguishable from an unknown one (404, never 403).
* **A rotate is a replacement.**  Every field is re-encrypted from the new
  map; an omitted optional field is gone.  A rotate is how a leaked key stops
  existing without waiting for a revoke.
* **Resolution fails closed.**  If a user-scope row exists but cannot be
  decrypted, the entity row is *not* tried: a broken key must be visible, not
  silently replaced by the company's key.
* **The database never sees plaintext.**  Secrets exist in memory for exactly
  the duration of an encrypt/decrypt call; audit rows carry field *names*.
"""

from __future__ import annotations

import logging
import os
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.credential import IntegrationCredential, IntegrationCredentialAudit
from src.services import credential_catalog as catalog
from src.services.credential_cipher import (
    CredentialCipher,
    CredentialCipherError,
    CredentialCipherUnavailable,
)

logger = logging.getLogger(__name__)

ScopeType = Literal["user", "entity"]

MAX_NAME_CHARS = 100


@dataclass(frozen=True)
class CredentialMetadata:
    """Everything a read may return: identity and shape, never a secret."""

    id: uuid.UUID
    provider_id: str
    category: str
    scope_type: str
    name: str
    fingerprint: str
    field_names: tuple[str, ...]
    status: str
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime
    rotated_at: datetime | None
    last_used_at: datetime | None

    @classmethod
    def from_row(cls, row: Any) -> CredentialMetadata:
        """Build from an ORM row or a column-selecting ``Row``.

        Deliberately touches only metadata columns; ``ciphertext`` and
        ``nonce`` are never read, so they cannot leak through this path.
        """
        return cls(
            id=row.id,
            provider_id=row.provider_id,
            category=row.category,
            scope_type=row.scope_type,
            name=row.name,
            fingerprint=row.fingerprint,
            field_names=tuple(row.field_names or ()),
            status=row.status,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            rotated_at=row.rotated_at,
            last_used_at=row.last_used_at,
        )


@dataclass(frozen=True)
class CredentialAuditEntry:
    """One audit row as a read returns it: field *names*, never values."""

    id: uuid.UUID
    credential_id: uuid.UUID | None
    actor_user_id: uuid.UUID | None
    action: str
    provider_id: str
    scope_type: str
    name: str
    detail: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class ResolvedCredential:
    """A decrypted credential handed to code that is entitled to use it."""

    credential_id: uuid.UUID
    provider_id: str
    scope_type: str
    name: str
    fields: dict[str, str]
    source: str  # "user" | "entity"

    def __repr__(self) -> str:
        """Never render the decrypted fields: repr is a log-safe surface."""
        return (
            f"ResolvedCredential(credential_id={self.credential_id!r}, "
            f"provider_id={self.provider_id!r}, scope_type={self.scope_type!r}, "
            f"name={self.name!r}, source={self.source!r}, fields=<redacted>)"
        )


class CredentialError(Exception):
    """Base service error carrying an HTTP status and a stable code."""

    status_code: int = 500

    def __init__(self, code: str, *, field: str | None = None) -> None:
        self.code = code
        self.field = field
        super().__init__(code if field is None else f"{code}:{field}")


class CredentialValidationError(CredentialError):
    status_code = 422


class CredentialNotFound(CredentialError):
    status_code = 404


class CredentialConflict(CredentialError):
    status_code = 409


class CredentialForbidden(CredentialError):
    status_code = 403


class CredentialUnavailable(CredentialError):
    status_code = 503


class CredentialRateLimited(CredentialError):
    """The actor has exhausted the hourly write budget (CONTRACT-KEYS-5)."""

    status_code = 429


#: Only metadata columns: ``list`` must never load ciphertext.
_METADATA_COLUMNS = (
    IntegrationCredential.id,
    IntegrationCredential.provider_id,
    IntegrationCredential.category,
    IntegrationCredential.scope_type,
    IntegrationCredential.name,
    IntegrationCredential.fingerprint,
    IntegrationCredential.field_names,
    IntegrationCredential.status,
    IntegrationCredential.created_by,
    IntegrationCredential.created_at,
    IntegrationCredential.updated_at,
    IntegrationCredential.rotated_at,
    IntegrationCredential.last_used_at,
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _provider(provider_id: str) -> catalog.ProviderSpec:
    try:
        return catalog.get_provider(provider_id)
    except catalog.UnknownProvider:
        raise CredentialValidationError("unknown_provider") from None


def _owner_column(scope_type: str):
    if scope_type == "user":
        return IntegrationCredential.user_id
    if scope_type == "entity":
        return IntegrationCredential.entity_id
    raise CredentialValidationError("invalid_scope", field="scope_type")


def _check_scope(provider: catalog.ProviderSpec, scope_type: str) -> None:
    _owner_column(scope_type)  # rejects an unknown scope name
    if scope_type not in catalog.allowed_scopes(provider):
        raise CredentialValidationError("scope_not_allowed", field="scope_type")


def _normalize_name(name: str) -> str:
    if not isinstance(name, str):
        raise CredentialValidationError("invalid_name", field="name")
    cleaned = name.strip()
    if not cleaned or len(cleaned) > MAX_NAME_CHARS:
        raise CredentialValidationError("invalid_name", field="name")
    if any(unicodedata.category(ch) == "Cc" for ch in cleaned):
        raise CredentialValidationError("invalid_name", field="name")
    return cleaned


def _validate_fields(
    provider: catalog.ProviderSpec, fields: Mapping[str, object]
) -> dict[str, str]:
    try:
        return catalog.validate_fields(provider, fields)
    except catalog.CredentialValidationError as exc:
        raise CredentialValidationError(exc.code, field=exc.field) from None


def _load_cipher() -> CredentialCipher:
    """The master key or a 503 — there is no in-between and no default key."""
    try:
        return CredentialCipher.from_env()
    except CredentialCipherUnavailable:
        raise CredentialUnavailable("vault_unavailable") from None


DEFAULT_WRITE_LIMIT_PER_HOUR = 30
MAX_WRITE_LIMIT_PER_HOUR = 1000


def _write_limit_per_hour() -> int:
    """The per-actor write ceiling (CONTRACT-KEYS-5).

    ``CREDENTIAL_WRITE_LIMIT_PER_HOUR`` defaults to 30 and is clamped to
    ``1..1000``.  An unset, empty or unparseable value falls back to 30: a
    typo must never fail open to unlimited, and 0 must not silently disable
    the guard -- it is clamped to 1.
    """
    raw = os.environ.get("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "").strip()
    if not raw:
        return DEFAULT_WRITE_LIMIT_PER_HOUR
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_WRITE_LIMIT_PER_HOUR
    return max(1, min(MAX_WRITE_LIMIT_PER_HOUR, value))


async def _enforce_write_rate_limit(
    db: AsyncSession, *, actor_id: uuid.UUID | None
) -> None:
    """Refuse a write that would exceed the actor's hourly audit-row budget.

    The counter is the existing audit table -- no new table, no Redis.  Every
    lifecycle action (created/rotated/revoked) is a row, so a loop of any
    write verb is bounded by the same budget.  The query is a read: a refused
    write inserts neither a credential nor an audit row.

    ``actor_id is None`` is a system/test caller and is not limited.  The
    audit trail already records such a row with a NULL actor, so there is no
    identity to count against.
    """
    if actor_id is None:
        return
    limit = _write_limit_per_hour()
    now = datetime.now(UTC)
    since = now - timedelta(hours=1)
    count = await db.scalar(
        select(func.count())
        .select_from(IntegrationCredentialAudit)
        .where(
            IntegrationCredentialAudit.actor_user_id == actor_id,
            IntegrationCredentialAudit.created_at >= since,
            IntegrationCredentialAudit.created_at <= now,
        )
    )
    if int(count or 0) >= limit:
        raise CredentialRateLimited("rate_limited")


def _audit_detail(
    provider_id: str, scope_type: str, name: str, field_names: tuple[str, ...]
) -> dict:
    return {
        "provider_id": provider_id,
        "scope_type": scope_type,
        "name": name,
        "field_names": list(field_names),
    }


def _audit_row(
    *,
    credential_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    action: str,
    provider_id: str,
    scope_type: str,
    name: str,
    field_names: tuple[str, ...],
    now: datetime,
) -> IntegrationCredentialAudit:
    return IntegrationCredentialAudit(
        credential_id=credential_id,
        actor_user_id=actor_id,
        action=action,
        provider_id=provider_id,
        scope_type=scope_type,
        name=name,
        detail=_audit_detail(provider_id, scope_type, name, field_names),
        created_at=now,
    )


async def _find_active(
    db: AsyncSession,
    *,
    provider_id: str,
    scope_type: str,
    owner_id: uuid.UUID,
    name: str,
) -> IntegrationCredential | None:
    stmt = select(IntegrationCredential).where(
        IntegrationCredential.provider_id == provider_id,
        IntegrationCredential.scope_type == scope_type,
        _owner_column(scope_type) == owner_id,
        IntegrationCredential.name == name,
        IntegrationCredential.status == "active",
    )
    return await db.scalar(stmt)


async def _get_owned_row(
    db: AsyncSession,
    *,
    credential_id: uuid.UUID,
    scope_type: str,
    owner_id: uuid.UUID,
    active_only: bool,
) -> IntegrationCredential:
    """Fetch by id **and** owner; an unknown and a foreign id look identical."""
    stmt = select(IntegrationCredential).where(
        IntegrationCredential.id == credential_id,
        IntegrationCredential.scope_type == scope_type,
        _owner_column(scope_type) == owner_id,
    )
    if active_only:
        stmt = stmt.where(IntegrationCredential.status == "active")
    row = await db.scalar(stmt)
    if row is None:
        raise CredentialNotFound("credential_not_found")
    return row


def _decrypt_row(row: Any, cipher: CredentialCipher) -> dict[str, str]:
    """Decrypt one row, whether it is an ORM object or a Core row mapping."""
    owner_id = row.user_id if row.scope_type == "user" else row.entity_id
    if owner_id is None:
        # A row the owner CHECK should have made impossible.  Fail closed.
        logger.warning(
            "credential %s for provider %s has no owner; refusing to resolve",
            row.id,
            row.provider_id,
        )
        raise CredentialUnavailable("vault_unavailable")
    try:
        return cipher.decrypt(
            ciphertext=row.ciphertext,
            nonce=row.nonce,
            key_version=row.key_version,
            credential_id=row.id,
            provider_id=row.provider_id,
            scope_type=row.scope_type,
            owner_id=owner_id,
        )
    except CredentialCipherError:
        # The class of failure only: no ciphertext, nonce, key or plaintext.
        logger.warning(
            "credential decryption failed for id=%s provider=%s",
            row.id,
            row.provider_id,
        )
        raise CredentialUnavailable("vault_unavailable") from None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def create_credential(
    db: AsyncSession,
    *,
    provider_id: str,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    name: str = "default",
    fields: Mapping[str, str],
    actor_id: uuid.UUID | None,
) -> CredentialMetadata:
    """Validate, encrypt and store one credential, plus its ``created`` audit."""
    provider = _provider(provider_id)
    _check_scope(provider, scope_type)
    clean_name = _normalize_name(name)
    validated = _validate_fields(provider, fields)

    # The budget is spent before any work that could leave a row behind.
    await _enforce_write_rate_limit(db, actor_id=actor_id)

    # Availability is checked before anything touches the database.
    cipher = _load_cipher()

    duplicate = await db.scalar(
        select(IntegrationCredential.id).where(
            IntegrationCredential.provider_id == provider.id,
            IntegrationCredential.scope_type == scope_type,
            _owner_column(scope_type) == owner_id,
            IntegrationCredential.name == clean_name,
            IntegrationCredential.status == "active",
        )
    )
    if duplicate is not None:
        raise CredentialConflict("duplicate_name")

    credential_id = uuid.uuid4()
    secret = cipher.encrypt(
        validated,
        credential_id=credential_id,
        provider_id=provider.id,
        scope_type=scope_type,
        owner_id=owner_id,
    )
    now = datetime.now(UTC)
    row = IntegrationCredential(
        id=credential_id,
        provider_id=provider.id,
        category=provider.category,
        scope_type=scope_type,
        user_id=owner_id if scope_type == "user" else None,
        entity_id=owner_id if scope_type == "entity" else None,
        name=clean_name,
        ciphertext=secret.ciphertext,
        nonce=secret.nonce,
        key_version=secret.key_version,
        fingerprint=secret.fingerprint,
        field_names=list(secret.field_names),
        status="active",
        created_by=actor_id,
        created_at=now,
        updated_at=now,
    )
    audit = _audit_row(
        credential_id=credential_id,
        actor_id=actor_id,
        action="created",
        provider_id=provider.id,
        scope_type=scope_type,
        name=clean_name,
        field_names=secret.field_names,
        now=now,
    )
    try:
        db.add(row)
        await db.flush()
        db.add(audit)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise CredentialConflict("duplicate_name") from None
    return CredentialMetadata.from_row(row)


async def list_credentials(
    db: AsyncSession,
    *,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    include_revoked: bool = False,
) -> list[CredentialMetadata]:
    """Owner-scoped metadata, active-only by default, never decrypted."""
    owner_column = _owner_column(scope_type)
    stmt = select(*_METADATA_COLUMNS).where(
        IntegrationCredential.scope_type == scope_type,
        owner_column == owner_id,
    )
    if not include_revoked:
        stmt = stmt.where(IntegrationCredential.status == "active")
    stmt = stmt.order_by(
        IntegrationCredential.category,
        IntegrationCredential.provider_id,
        IntegrationCredential.name,
    )
    rows = (await db.execute(stmt)).all()
    return [CredentialMetadata.from_row(row) for row in rows]


async def rotate_credential(
    db: AsyncSession,
    *,
    credential_id: uuid.UUID,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    fields: Mapping[str, str],
    actor_id: uuid.UUID | None,
    name: str | None = None,
) -> CredentialMetadata:
    """Replace every field of an active, owned credential; audit ``rotated``."""
    row = await _get_owned_row(
        db,
        credential_id=credential_id,
        scope_type=scope_type,
        owner_id=owner_id,
        active_only=True,
    )
    provider = _provider(row.provider_id)
    _check_scope(provider, scope_type)
    clean_name = row.name if name is None else _normalize_name(name)
    validated = _validate_fields(provider, fields)

    # An active, owned row was found and the replacement validated; spend the
    # budget before the encryption/update can change anything.
    await _enforce_write_rate_limit(db, actor_id=actor_id)

    cipher = _load_cipher()

    if name is not None and clean_name != row.name:
        collision = await db.scalar(
            select(IntegrationCredential.id).where(
                IntegrationCredential.provider_id == row.provider_id,
                IntegrationCredential.scope_type == scope_type,
                _owner_column(scope_type) == owner_id,
                IntegrationCredential.name == clean_name,
                IntegrationCredential.status == "active",
                IntegrationCredential.id != row.id,
            )
        )
        if collision is not None:
            raise CredentialConflict("duplicate_name")

    secret = cipher.encrypt(
        validated,
        credential_id=row.id,
        provider_id=row.provider_id,
        scope_type=row.scope_type,
        owner_id=owner_id,
    )
    now = datetime.now(UTC)
    row.ciphertext = secret.ciphertext
    row.nonce = secret.nonce
    row.key_version = secret.key_version
    row.fingerprint = secret.fingerprint
    row.field_names = list(secret.field_names)
    row.name = clean_name
    row.rotated_at = now
    row.updated_at = now
    audit = _audit_row(
        credential_id=row.id,
        actor_id=actor_id,
        action="rotated",
        provider_id=row.provider_id,
        scope_type=row.scope_type,
        name=clean_name,
        field_names=secret.field_names,
        now=now,
    )
    try:
        db.add(audit)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise CredentialConflict("duplicate_name") from None
    return CredentialMetadata.from_row(row)


async def revoke_credential(
    db: AsyncSession,
    *,
    credential_id: uuid.UUID,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    actor_id: uuid.UUID | None,
) -> CredentialMetadata:
    """Soft-revoke an owned credential; a second call is a no-op (one audit row)."""
    row = await _get_owned_row(
        db,
        credential_id=credential_id,
        scope_type=scope_type,
        owner_id=owner_id,
        active_only=False,
    )
    if row.status == "revoked":
        # Idempotent: the row is already revoked, so this writes nothing and
        # must not consume a rate-limit slot.
        return CredentialMetadata.from_row(row)

    await _enforce_write_rate_limit(db, actor_id=actor_id)

    now = datetime.now(UTC)
    row.status = "revoked"
    row.updated_at = now
    audit = _audit_row(
        credential_id=row.id,
        actor_id=actor_id,
        action="revoked",
        provider_id=row.provider_id,
        scope_type=row.scope_type,
        name=row.name,
        field_names=tuple(row.field_names or ()),
        now=now,
    )
    try:
        db.add(audit)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise
    return CredentialMetadata.from_row(row)


async def resolve_credential(
    db: AsyncSession,
    *,
    provider_id: str,
    user_id: uuid.UUID | None = None,
    entity_id: uuid.UUID | None = None,
    name: str = "default",
) -> ResolvedCredential | None:
    """Return the effective credential: user row first, then entity row.

    A row that exists but cannot be decrypted raises
    :class:`CredentialUnavailable`; it never falls through to the next scope
    and never invokes the env fallback (F3 owns that).
    """
    provider = _provider(provider_id)
    clean_name = _normalize_name(name)
    scopes = catalog.allowed_scopes(provider)

    if "user" in scopes and user_id is not None:
        # Core table select, deliberately different from the entity branch
        # below: under ``ENTITY_SCOPE_MODE=enforce`` the T3 ``do_orm_execute``
        # listener ANDs ``entity_id = <bound entity>`` onto every ORM SELECT of
        # ``IntegrationCredential``.  A user-scope row has ``entity_id NULL``,
        # so an ORM lookup would hide the caller's own key on any
        # entity-scoped request (the chat route is one).  ``select(Table)``
        # carries no ORM entity, which is the documented escape hatch in
        # ``tenancy/scope_enforcement.py``; the query is pinned to the
        # caller's ``user_id`` here, so bypassing the entity filter cannot
        # widen access -- user-scope credentials are deliberately not
        # entity-scoped.  The entity branch stays ORM so ``enforce`` keeps
        # filtering it by the bound entity.
        user_table = IntegrationCredential.__table__
        stmt = select(user_table).where(
            user_table.c.provider_id == provider.id,
            user_table.c.scope_type == "user",
            user_table.c.user_id == user_id,
            user_table.c.name == clean_name,
            user_table.c.status == "active",
        )
        row = (await db.execute(stmt)).mappings().first()
        if row is not None:
            cipher = _load_cipher()
            fields = _decrypt_row(row, cipher)
            return ResolvedCredential(
                credential_id=row.id,
                provider_id=row.provider_id,
                scope_type=row.scope_type,
                name=row.name,
                fields=fields,
                source="user",
            )

    if "entity" in scopes and entity_id is not None:
        row = await _find_active(
            db,
            provider_id=provider.id,
            scope_type="entity",
            owner_id=entity_id,
            name=clean_name,
        )
        if row is not None:
            cipher = _load_cipher()
            fields = _decrypt_row(row, cipher)
            return ResolvedCredential(
                credential_id=row.id,
                provider_id=row.provider_id,
                scope_type=row.scope_type,
                name=row.name,
                fields=fields,
                source="entity",
            )

    return None


async def list_audit_entries(
    db: AsyncSession,
    *,
    scope_type: ScopeType,
    owner_id: uuid.UUID,
    limit: int = 50,
) -> list[CredentialAuditEntry]:
    """Return one owner's audit trail, newest first.

    The join exists only to prove the credential belongs to ``owner_id``; the
    select list is the audit table's own columns, so a ciphertext is never
    loaded into memory on this path.  ``detail`` is returned exactly as stored
    (field names, provider, scope, name) -- nothing here adds a value.
    """
    owner_column = _owner_column(scope_type)
    stmt = (
        select(
            IntegrationCredentialAudit.id,
            IntegrationCredentialAudit.credential_id,
            IntegrationCredentialAudit.actor_user_id,
            IntegrationCredentialAudit.action,
            IntegrationCredentialAudit.provider_id,
            IntegrationCredentialAudit.scope_type,
            IntegrationCredentialAudit.name,
            IntegrationCredentialAudit.detail,
            IntegrationCredentialAudit.created_at,
        )
        .join(
            IntegrationCredential,
            IntegrationCredentialAudit.credential_id == IntegrationCredential.id,
        )
        .where(
            IntegrationCredential.scope_type == scope_type,
            owner_column == owner_id,
        )
        .order_by(IntegrationCredentialAudit.created_at.desc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    return [
        CredentialAuditEntry(
            id=row.id,
            credential_id=row.credential_id,
            actor_user_id=row.actor_user_id,
            action=row.action,
            provider_id=row.provider_id,
            scope_type=row.scope_type,
            name=row.name,
            detail=row.detail,
            created_at=row.created_at,
        )
        for row in rows
    ]
