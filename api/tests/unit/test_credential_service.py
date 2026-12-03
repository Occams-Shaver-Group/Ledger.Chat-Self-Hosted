"""Unit tests for the credential service (CONTRACT-KEYS-1).

Every test runs against a real in-memory SQLite schema with real rows: the
properties under test are storage facts (ciphertext only in the column, a
partial unique index, an audit row per lifecycle event) that a mock could
only pretend to have.

Two invariants are worth stating because they shape most of the tests:

* **Ownership is part of the query.**  A foreign id and an unknown id both
  produce 404/empty, and a failed attempt leaves the row untouched.
* **Resolution fails closed.**  A row that exists but cannot be decrypted
  raises 503; it never falls through to the entity row and never returns a
  partial answer.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.credential import IntegrationCredential, IntegrationCredentialAudit
from src.services.credential_service import (
    CredentialConflict,
    CredentialMetadata,
    CredentialNotFound,
    CredentialUnavailable,
    CredentialValidationError,
    ResolvedCredential,
    create_credential,
    list_credentials,
    resolve_credential,
    revoke_credential,
    rotate_credential,
)

MASTER_KEY = bytes(range(32))
USER_A = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
USER_B = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
ENTITY_A = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
ENTITY_B = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")
ACTOR = uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")

SECRET_USER = "sk-test-user-secret-0000000000001"
SECRET_ENTITY = "sk-test-entity-secret-00000000001"
SECRET_ROTATED = "sk-test-rotated-secret-0000000001"

#: The same physical schema migration 065 creates, expressed for SQLite.
#: ``users``/``entities`` exist so the foreign keys resolve; SQLite does not
#: enforce them unless ``PRAGMA foreign_keys`` is on, which is exactly how the
#: rest of this suite's SQLite fixtures behave.
_SQLITE_SCHEMA = [
    "CREATE TABLE users (id CHAR(36) PRIMARY KEY)",
    "CREATE TABLE entities (id CHAR(36) PRIMARY KEY)",
    """
    CREATE TABLE integration_credentials (
        id CHAR(36) PRIMARY KEY,
        provider_id VARCHAR(64) NOT NULL,
        category VARCHAR(32) NOT NULL,
        scope_type VARCHAR(16) NOT NULL,
        user_id CHAR(36),
        entity_id CHAR(36),
        name VARCHAR(100) NOT NULL DEFAULT 'default',
        ciphertext BLOB NOT NULL,
        nonce BLOB NOT NULL,
        key_version VARCHAR(32) NOT NULL,
        fingerprint VARCHAR(32) NOT NULL,
        field_names JSON NOT NULL,
        status VARCHAR(16) NOT NULL DEFAULT 'active',
        created_by CHAR(36),
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        rotated_at DATETIME,
        last_used_at DATETIME,
        CONSTRAINT ck_integration_credentials_scope_type
            CHECK (scope_type IN ('user', 'entity')),
        CONSTRAINT ck_integration_credentials_status
            CHECK (status IN ('active', 'revoked')),
        CONSTRAINT ck_integration_credentials_owner CHECK (
            (scope_type = 'user' AND user_id IS NOT NULL AND entity_id IS NULL)
            OR (scope_type = 'entity' AND entity_id IS NOT NULL AND user_id IS NULL)
        ),
        FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE CASCADE,
        FOREIGN KEY (entity_id) REFERENCES entities (id) ON DELETE CASCADE,
        FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL
    )
    """,
    """
    CREATE UNIQUE INDEX uq_integration_credentials_user_name
        ON integration_credentials (provider_id, user_id, name)
        WHERE scope_type = 'user' AND status = 'active'
    """,
    """
    CREATE UNIQUE INDEX uq_integration_credentials_entity_name
        ON integration_credentials (provider_id, entity_id, name)
        WHERE scope_type = 'entity' AND status = 'active'
    """,
    """
    CREATE INDEX ix_integration_credentials_user_provider
        ON integration_credentials (user_id, provider_id)
    """,
    """
    CREATE INDEX ix_integration_credentials_entity_provider
        ON integration_credentials (entity_id, provider_id)
    """,
    """
    CREATE TABLE integration_credential_audit (
        id CHAR(36) PRIMARY KEY,
        credential_id CHAR(36),
        actor_user_id CHAR(36),
        action VARCHAR(16) NOT NULL,
        provider_id VARCHAR(64) NOT NULL,
        scope_type VARCHAR(16) NOT NULL,
        name VARCHAR(100) NOT NULL,
        detail JSON NOT NULL DEFAULT '{}',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CONSTRAINT ck_integration_credential_audit_action
            CHECK (action IN ('created', 'rotated', 'revoked')),
        FOREIGN KEY (credential_id) REFERENCES integration_credentials (id)
            ON DELETE RESTRICT,
        FOREIGN KEY (actor_user_id) REFERENCES users (id) ON DELETE SET NULL
    )
    """,
]


@pytest.fixture(autouse=True)
def _master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts with a valid master key; a test may delete it."""
    monkeypatch.setenv(
        "CREDENTIALS_MASTER_KEY", base64.b64encode(MASTER_KEY).decode("ascii")
    )
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY_ID", "v1")


@pytest.fixture
async def db() -> AsyncSession:
    """A real async SQLite session plus its captured SQL statements."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _capture(_conn, _cursor, statement, _parameters, _context, _many) -> None:
        statements.append(statement)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        session.sync_session.info["statements"] = statements
        yield session
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _create(db: AsyncSession, **overrides) -> CredentialMetadata:
    kwargs: dict = {
        "provider_id": "llm.deepseek",
        "scope_type": "user",
        "owner_id": USER_A,
        "name": "default",
        "fields": {"api_key": SECRET_USER},
        "actor_id": ACTOR,
    }
    kwargs.update(overrides)
    return await create_credential(db, **kwargs)


async def _row(db: AsyncSession, credential_id: uuid.UUID) -> IntegrationCredential:
    row = await db.scalar(
        select(IntegrationCredential).where(IntegrationCredential.id == credential_id)
    )
    assert row is not None
    return row


async def _count(db: AsyncSession, model) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)))


# ---------------------------------------------------------------------------
# Create / list / revoke
# ---------------------------------------------------------------------------


async def test_create_user_credential_stores_only_ciphertext(db: AsyncSession) -> None:
    meta = await _create(db)

    assert isinstance(meta, CredentialMetadata)
    assert meta.provider_id == "llm.deepseek"
    assert meta.category == "llm"
    assert meta.scope_type == "user"
    assert meta.name == "default"
    assert meta.status == "active"
    assert meta.field_names == ("api_key",)
    assert meta.created_by == ACTOR
    assert meta.created_at is not None
    assert meta.updated_at is not None
    assert meta.rotated_at is None
    assert meta.last_used_at is None
    assert not hasattr(meta, "ciphertext")
    assert not hasattr(meta, "nonce")
    assert SECRET_USER not in repr(meta)

    row = await _row(db, meta.id)
    assert row.user_id == USER_A
    assert row.entity_id is None
    assert row.status == "active"
    assert row.key_version == "v1"
    assert row.fingerprint == meta.fingerprint
    assert row.field_names == ["api_key"]
    assert len(row.nonce) == 12
    assert row.ciphertext
    assert SECRET_USER.encode("utf-8") not in row.ciphertext
    assert json.dumps({"api_key": SECRET_USER}, sort_keys=True, separators=(",", ":")).encode() not in row.ciphertext
    assert SECRET_USER not in repr(row)


async def test_entity_lifecycle_list_revoke_and_recreate(db: AsyncSession) -> None:
    meta = await _create(
        db,
        provider_id="payments.stripe",
        scope_type="entity",
        owner_id=ENTITY_A,
        fields={"secret_key": SECRET_ENTITY},
    )
    assert meta.scope_type == "entity"
    assert meta.category == "payments"

    listed = await list_credentials(db, scope_type="entity", owner_id=ENTITY_A)
    assert [m.id for m in listed] == [meta.id]
    assert listed[0].name == "default"

    revoked = await revoke_credential(
        db,
        credential_id=meta.id,
        scope_type="entity",
        owner_id=ENTITY_A,
        actor_id=ACTOR,
    )
    assert revoked.status == "revoked"
    assert revoked.updated_at is not None

    assert await list_credentials(db, scope_type="entity", owner_id=ENTITY_A) == []
    everything = await list_credentials(
        db, scope_type="entity", owner_id=ENTITY_A, include_revoked=True
    )
    assert [m.id for m in everything] == [meta.id]
    assert everything[0].status == "revoked"

    replacement = await _create(
        db,
        provider_id="payments.stripe",
        scope_type="entity",
        owner_id=ENTITY_A,
        fields={"secret_key": "sk-test-stripe-replacement"},
    )
    assert replacement.id != meta.id
    active = await list_credentials(db, scope_type="entity", owner_id=ENTITY_A)
    assert [m.id for m in active] == [replacement.id]


async def test_duplicate_active_name_conflicts_and_writes_nothing(
    db: AsyncSession,
) -> None:
    first = await _create(db)

    with pytest.raises(CredentialConflict) as exc_info:
        await _create(db, fields={"api_key": "sk-test-duplicate"})

    assert exc_info.value.code == "duplicate_name"
    assert exc_info.value.status_code == 409
    assert await _count(db, IntegrationCredential) == 1
    assert await _count(db, IntegrationCredentialAudit) == 1
    assert SECRET_USER not in str(exc_info.value)

    await revoke_credential(
        db,
        credential_id=first.id,
        scope_type="user",
        owner_id=USER_A,
        actor_id=ACTOR,
    )
    second = await _create(db, fields={"api_key": "sk-test-duplicate"})
    assert second.id != first.id


async def test_the_partial_unique_index_is_the_backstop(db: AsyncSession) -> None:
    """Even a direct insert (bypassing the service) cannot duplicate an active name."""
    meta = await _create(db)
    now = datetime.now(UTC)
    duplicate = IntegrationCredential(
        id=uuid.uuid4(),
        provider_id=meta.provider_id,
        category="llm",
        scope_type="user",
        user_id=USER_A,
        entity_id=None,
        name="default",
        ciphertext=b"not-a-real-ciphertext",
        nonce=b"0" * 12,
        key_version="v1",
        fingerprint="0" * 16,
        field_names=["api_key"],
        status="active",
        created_by=ACTOR,
        created_at=now,
        updated_at=now,
    )
    db.add(duplicate)
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()

    # A revoked duplicate is allowed: that is how a name is reused.
    duplicate.status = "revoked"
    db.add(duplicate)
    await db.commit()


async def test_list_orders_by_category_provider_and_name(db: AsyncSession) -> None:
    await _create(
        db,
        provider_id="payments.stripe",
        scope_type="entity",
        owner_id=ENTITY_A,
        name="z",
        fields={"secret_key": "sk-test-order-1"},
    )
    await _create(
        db,
        provider_id="ecommerce.gumroad",
        scope_type="entity",
        owner_id=ENTITY_A,
        name="a",
        fields={"access_token": "sk-test-order-2"},
    )
    await _create(
        db,
        provider_id="llm.deepseek",
        scope_type="entity",
        owner_id=ENTITY_A,
        name="m",
        fields={"api_key": "sk-test-order-3"},
    )
    await _create(
        db,
        provider_id="llm.deepseek",
        scope_type="entity",
        owner_id=ENTITY_A,
        name="b",
        fields={"api_key": "sk-test-order-4"},
    )

    listed = await list_credentials(db, scope_type="entity", owner_id=ENTITY_A)

    assert [(m.category, m.provider_id, m.name) for m in listed] == [
        ("ecommerce", "ecommerce.gumroad", "a"),
        ("llm", "llm.deepseek", "b"),
        ("llm", "llm.deepseek", "m"),
        ("payments", "payments.stripe", "z"),
    ]


async def test_list_never_selects_ciphertext(db: AsyncSession) -> None:
    await _create(db)
    statements: list[str] = db.sync_session.info["statements"]
    statements.clear()

    listed = await list_credentials(db, scope_type="user", owner_id=USER_A)

    assert listed
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    assert selects
    for statement in selects:
        lowered = statement.lower()
        assert "ciphertext" not in lowered
        assert "nonce" not in lowered
    assert not hasattr(listed[0], "ciphertext")
    assert not hasattr(listed[0], "nonce")


# ---------------------------------------------------------------------------
# Rotate
# ---------------------------------------------------------------------------


async def test_rotate_replaces_the_secret_and_audits_it(db: AsyncSession) -> None:
    meta = await _create(
        db,
        fields={"api_key": "sk-test-old-secret", "base_url": "https://old.example.test"},
    )
    before = await _row(db, meta.id)
    old_ciphertext, old_nonce, old_fingerprint = (
        before.ciphertext,
        before.nonce,
        before.fingerprint,
    )

    rotated = await rotate_credential(
        db,
        credential_id=meta.id,
        scope_type="user",
        owner_id=USER_A,
        fields={"api_key": SECRET_ROTATED},
        actor_id=ACTOR,
    )

    assert rotated.id == meta.id
    assert rotated.status == "active"
    assert rotated.name == "default"
    assert rotated.fingerprint != old_fingerprint
    # A rotate is a replacement, not a merge: base_url is gone.
    assert rotated.field_names == ("api_key",)
    assert rotated.rotated_at is not None
    after = await _row(db, meta.id)
    assert after.ciphertext != old_ciphertext
    assert after.nonce != old_nonce
    assert after.rotated_at is not None

    resolved = await resolve_credential(db, provider_id="llm.deepseek", user_id=USER_A)
    assert resolved is not None
    assert resolved.credential_id == meta.id
    assert resolved.source == "user"
    assert resolved.fields == {"api_key": SECRET_ROTATED}
    assert "sk-test-old-secret" not in resolved.fields.values()


async def test_rotate_can_rename_and_rejects_a_colliding_name(db: AsyncSession) -> None:
    first = await _create(db)
    second = await _create(db, name="second", fields={"api_key": "sk-test-second"})

    renamed = await rotate_credential(
        db,
        credential_id=first.id,
        scope_type="user",
        owner_id=USER_A,
        fields={"api_key": "sk-test-first-renamed"},
        actor_id=ACTOR,
        name="  renamed  ",
    )
    assert renamed.name == "renamed"

    with pytest.raises(CredentialConflict) as exc_info:
        await rotate_credential(
            db,
            credential_id=renamed.id,
            scope_type="user",
            owner_id=USER_A,
            fields={"api_key": "sk-test-conflict"},
            actor_id=ACTOR,
            name="second",
        )
    assert exc_info.value.code == "duplicate_name"
    assert (await _row(db, second.id)).name == "second"


# ---------------------------------------------------------------------------
# Ownership and scope
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scope_type", "owner", "intruder"),
    [
        ("user", USER_A, USER_B),
        ("entity", ENTITY_A, ENTITY_B),
    ],
    ids=["user", "entity"],
)
async def test_a_foreign_owner_cannot_see_or_change_a_credential(
    db: AsyncSession, scope_type: str, owner: uuid.UUID, intruder: uuid.UUID
) -> None:
    fields = {"api_key": "sk-test-owned"}
    meta = await _create(
        db, provider_id="llm.deepseek", scope_type=scope_type, owner_id=owner, fields=fields
    )

    assert await list_credentials(db, scope_type=scope_type, owner_id=intruder) == []

    with pytest.raises(CredentialNotFound) as rotate_error:
        await rotate_credential(
            db,
            credential_id=meta.id,
            scope_type=scope_type,
            owner_id=intruder,
            fields={"api_key": "sk-test-stolen"},
            actor_id=ACTOR,
        )
    assert rotate_error.value.status_code == 404

    with pytest.raises(CredentialNotFound) as revoke_error:
        await revoke_credential(
            db,
            credential_id=meta.id,
            scope_type=scope_type,
            owner_id=intruder,
            actor_id=ACTOR,
        )
    assert revoke_error.value.status_code == 404

    still = await _row(db, meta.id)
    assert still.status == "active"
    assert still.fingerprint == meta.fingerprint

    resolved = await resolve_credential(
        db,
        provider_id="llm.deepseek",
        user_id=owner if scope_type == "user" else None,
        entity_id=owner if scope_type == "entity" else None,
    )
    assert resolved is not None
    assert resolved.fields == fields


async def test_an_unknown_id_is_not_found(db: AsyncSession) -> None:
    with pytest.raises(CredentialNotFound):
        await revoke_credential(
            db,
            credential_id=uuid.uuid4(),
            scope_type="user",
            owner_id=USER_A,
            actor_id=ACTOR,
        )


async def test_the_scope_is_not_inferred_from_the_owner_column(db: AsyncSession) -> None:
    shared = uuid.uuid4()
    await _create(db, scope_type="user", owner_id=shared, fields={"api_key": "sk-test-shared"})

    assert await list_credentials(db, scope_type="entity", owner_id=shared) == []
    assert await resolve_credential(db, provider_id="llm.deepseek", entity_id=shared) is None


async def test_a_payment_provider_cannot_be_stored_for_a_user(
    db: AsyncSession,
) -> None:
    with pytest.raises(CredentialValidationError) as exc_info:
        await _create(
            db,
            provider_id="payments.stripe",
            scope_type="user",
            owner_id=USER_A,
            fields={"secret_key": "sk-test-stripe-user"},
        )
    assert exc_info.value.code == "scope_not_allowed"
    assert exc_info.value.status_code == 422
    assert await _count(db, IntegrationCredential) == 0

    meta = await _create(
        db,
        provider_id="llm.deepseek",
        scope_type="entity",
        owner_id=ENTITY_A,
        fields={"api_key": "sk-test-entity-llm"},
    )
    assert meta.scope_type == "entity"


async def test_an_unknown_scope_name_is_rejected(db: AsyncSession) -> None:
    with pytest.raises(CredentialValidationError) as exc_info:
        await _create(db, scope_type="tenant")

    assert exc_info.value.code == "invalid_scope"
    assert exc_info.value.field == "scope_type"


async def test_catalog_errors_become_service_validation_errors(
    db: AsyncSession,
) -> None:
    with pytest.raises(CredentialValidationError) as unknown_provider:
        await _create(db, provider_id="llm.nope")
    assert unknown_provider.value.code == "unknown_provider"
    assert unknown_provider.value.status_code == 422

    with pytest.raises(CredentialValidationError) as unknown_field:
        await _create(db, fields={"api_key": "sk-test-1", "rogue": "sk-test-rogue"})
    assert unknown_field.value.code == "unknown_field"
    assert unknown_field.value.field == "rogue"
    assert "sk-test-rogue" not in str(unknown_field.value)

    with pytest.raises(CredentialValidationError) as required:
        await _create(db, fields={})
    assert required.value.code == "required_field"
    assert required.value.field == "api_key"


async def test_names_are_trimmed_and_control_characters_are_rejected(
    db: AsyncSession,
) -> None:
    meta = await _create(db, name="  production  ")
    assert meta.name == "production"

    for bad_name in ("", "   ", "bad\nname", "bad\tname"):
        with pytest.raises(CredentialValidationError) as exc_info:
            await _create(
                db, name=bad_name, fields={"api_key": "sk-test-bad-name"}
            )
        assert exc_info.value.code == "invalid_name"
        assert exc_info.value.field == "name"

    with pytest.raises(CredentialValidationError):
        await _create(db, name="x" * 101, fields={"api_key": "sk-test-long-name"})

    longest = await _create(db, name="y" * 100, fields={"api_key": "sk-test-max-name"})
    assert longest.name == "y" * 100


# ---------------------------------------------------------------------------
# Resolve
# ---------------------------------------------------------------------------


async def test_resolve_prefers_the_user_row_over_the_entity_row(
    db: AsyncSession,
) -> None:
    user_meta = await _create(
        db,
        scope_type="user",
        owner_id=USER_A,
        fields={"api_key": "sk-test-user-precedence"},
    )
    entity_meta = await _create(
        db,
        scope_type="entity",
        owner_id=ENTITY_A,
        fields={"api_key": "sk-test-entity-precedence"},
    )

    both = await resolve_credential(
        db, provider_id="llm.deepseek", user_id=USER_A, entity_id=ENTITY_A
    )
    assert both is not None
    assert both.source == "user"
    assert both.credential_id == user_meta.id
    assert both.fields == {"api_key": "sk-test-user-precedence"}

    entity_only = await resolve_credential(
        db, provider_id="llm.deepseek", entity_id=ENTITY_A
    )
    assert entity_only is not None
    assert entity_only.source == "entity"
    assert entity_only.credential_id == entity_meta.id
    assert entity_only.fields == {"api_key": "sk-test-entity-precedence"}


def test_resolved_credential_repr_redacts_the_fields() -> None:
    """A decrypted object must be safe to interpolate into a log line."""
    resolved = ResolvedCredential(
        credential_id=uuid.uuid4(),
        provider_id="llm.deepseek",
        scope_type="user",
        name="default",
        fields={"api_key": "sk-test-repr-leak"},
        source="user",
    )
    rendered = repr(resolved)
    assert "sk-test-repr-leak" not in rendered
    assert "fields=<redacted>" in rendered


async def test_resolve_returns_none_when_no_row_exists(db: AsyncSession) -> None:
    assert (
        await resolve_credential(
            db, provider_id="llm.deepseek", user_id=USER_A, entity_id=ENTITY_A
        )
        is None
    )
    assert await resolve_credential(db, provider_id="llm.deepseek") is None


async def test_resolve_honours_the_name(db: AsyncSession) -> None:
    default = await _create(db)
    backup = await _create(
        db, name="backup", fields={"api_key": "sk-test-backup-secret"}
    )

    resolved_backup = await resolve_credential(
        db, provider_id="llm.deepseek", user_id=USER_A, name="backup"
    )
    assert resolved_backup is not None
    assert resolved_backup.credential_id == backup.id

    resolved_default = await resolve_credential(
        db, provider_id="llm.deepseek", user_id=USER_A
    )
    assert resolved_default is not None
    assert resolved_default.credential_id == default.id
    assert resolved_default.name == "default"


async def test_a_revoked_credential_does_not_resolve(db: AsyncSession) -> None:
    meta = await _create(db)
    await revoke_credential(
        db,
        credential_id=meta.id,
        scope_type="user",
        owner_id=USER_A,
        actor_id=ACTOR,
    )

    assert (
        await resolve_credential(db, provider_id="llm.deepseek", user_id=USER_A) is None
    )


async def test_resolve_rejects_an_unknown_provider(db: AsyncSession) -> None:
    with pytest.raises(CredentialValidationError) as exc_info:
        await resolve_credential(db, provider_id="llm.nope", user_id=USER_A)

    assert exc_info.value.code == "unknown_provider"


async def test_a_broken_ciphertext_fails_closed_without_falling_back(
    db: AsyncSession,
) -> None:
    await _create(
        db,
        scope_type="entity",
        owner_id=ENTITY_A,
        fields={"api_key": "sk-test-entity-good"},
    )
    user_meta = await _create(
        db,
        scope_type="user",
        owner_id=USER_A,
        fields={"api_key": "sk-test-user-good"},
    )

    row = await _row(db, user_meta.id)
    row.ciphertext = bytes([row.ciphertext[0] ^ 0xFF]) + row.ciphertext[1:]
    await db.commit()

    with pytest.raises(CredentialUnavailable) as exc_info:
        await resolve_credential(
            db, provider_id="llm.deepseek", user_id=USER_A, entity_id=ENTITY_A
        )
    assert exc_info.value.code == "vault_unavailable"
    assert exc_info.value.status_code == 503
    assert SECRET_USER not in str(exc_info.value)

    # The entity row is intact and is still the answer when the user asks
    # only for the entity scope.
    entity_only = await resolve_credential(
        db, provider_id="llm.deepseek", entity_id=ENTITY_A
    )
    assert entity_only is not None
    assert entity_only.fields == {"api_key": "sk-test-entity-good"}


# ---------------------------------------------------------------------------
# Vault unavailable
# ---------------------------------------------------------------------------


async def test_create_refuses_before_writing_when_the_vault_is_unavailable(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CREDENTIALS_MASTER_KEY")

    with pytest.raises(CredentialUnavailable) as exc_info:
        await _create(db)

    assert exc_info.value.code == "vault_unavailable"
    assert await _count(db, IntegrationCredential) == 0
    assert await _count(db, IntegrationCredentialAudit) == 0

    # Metadata reads do not need the key.
    assert await list_credentials(db, scope_type="user", owner_id=USER_A) == []


async def test_a_missing_master_key_fails_closed_at_resolve(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create(
        db,
        scope_type="entity",
        owner_id=ENTITY_A,
        fields={"api_key": "sk-test-entity-good"},
    )
    user_meta = await _create(db)
    assert user_meta.id

    monkeypatch.delenv("CREDENTIALS_MASTER_KEY")

    with pytest.raises(CredentialUnavailable):
        await resolve_credential(
            db, provider_id="llm.deepseek", user_id=USER_A, entity_id=ENTITY_A
        )


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


async def test_audit_rows_record_field_names_only_and_idempotent_revoke_adds_none(
    db: AsyncSession,
) -> None:
    meta = await _create(db, fields={"api_key": "sk-test-audit-secret"})
    await rotate_credential(
        db,
        credential_id=meta.id,
        scope_type="user",
        owner_id=USER_A,
        fields={"api_key": "sk-test-audit-rotated"},
        actor_id=ACTOR,
    )
    revoked = await revoke_credential(
        db,
        credential_id=meta.id,
        scope_type="user",
        owner_id=USER_A,
        actor_id=ACTOR,
    )
    revoked_again = await revoke_credential(
        db,
        credential_id=meta.id,
        scope_type="user",
        owner_id=USER_A,
        actor_id=ACTOR,
    )
    assert revoked.status == "revoked"
    assert revoked_again.status == "revoked"

    audits = (await db.scalars(select(IntegrationCredentialAudit))).all()
    assert len(audits) == 3
    assert sorted(a.action for a in audits) == ["created", "revoked", "rotated"]

    for audit in audits:
        assert set(audit.detail) == {"provider_id", "scope_type", "name", "field_names"}
        assert audit.detail["provider_id"] == "llm.deepseek"
        assert audit.detail["scope_type"] == "user"
        assert audit.detail["name"] == "default"
        assert audit.detail["field_names"] == ["api_key"]
        assert audit.provider_id == "llm.deepseek"
        assert audit.scope_type == "user"
        assert audit.name == "default"
        assert audit.credential_id == meta.id
        assert audit.actor_user_id == ACTOR
        assert audit.created_at is not None
        blob = json.dumps(audit.detail)
        assert "sk-test-audit-secret" not in blob
        assert "sk-test-audit-rotated" not in blob
        assert "sk-test" not in repr(audit)
