"""Unit tests for request-scoped LLM credential resolution (CONTRACT-KEYS-3).

Every test runs against a real in-memory SQLite schema with real rows and the
real cipher, because the properties under test are storage facts: precedence,
fail-closed decryption, and an override that is installed and reset.

The tenancy coupling gets its own section: a user-scope row has
``entity_id NULL``, and under ``ENTITY_SCOPE_MODE=enforce`` an ORM lookup is
filtered by the bound entity, so the resolver must use a Core table select for
the user branch while the entity branch stays ORM-filtered.
"""

from __future__ import annotations

import base64
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.credential import IntegrationCredential
from src.services import llm_config
from src.services.credential_cipher import CredentialCipher
from src.services.credential_service import (
    CredentialUnavailable,
    create_credential,
    resolve_credential,
)
from src.services.llm_credential import (
    ResolvedLlmCredential,
    resolve_llm_credential,
    use_llm_credential,
)
from src.tenancy.scope_enforcement import entity_scope
from tests.unit.credential_api_support import (
    _SQLITE_SCHEMA,
    ENTITY_A,
    ENTITY_B,
    MASTER_KEY,
    USER_A,
    USER_B,
)

ACTOR = uuid.UUID("eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee")

SECRET_USER = "sk-test-user-secret-0000000000001"
SECRET_USER_ALT = "sk-test-user-secret-0000000000002"
SECRET_ENTITY = "sk-test-entity-secret-00000000001"
SECRET_JEV = "sk-test-jev-secret-00000000000001"
CONFIG_KEY = "sk-test-config-key-0000000000001"


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid master key, no vault, no override, and the config restored."""
    monkeypatch.setenv(
        "CREDENTIALS_MASTER_KEY", base64.b64encode(MASTER_KEY).decode("ascii")
    )
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY_ID", "v1")
    monkeypatch.delenv("LLM_VAULT_URL", raising=False)
    monkeypatch.delenv("LLM_CREDENTIAL_PROVIDER", raising=False)
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    before = dict(llm_config._config)
    yield
    llm_config._config.clear()
    llm_config._config.update(before)


@pytest.fixture
async def db() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


def _set_config_key(key: str = CONFIG_KEY) -> None:
    llm_config._config["api_key"] = key


async def _create(db: AsyncSession, **overrides):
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


def _tamper(row: IntegrationCredential) -> None:
    row.ciphertext = bytes([row.ciphertext[0] ^ 0xFF]) + row.ciphertext[1:]


# ---------------------------------------------------------------------------
# Precedence
# ---------------------------------------------------------------------------


async def test_user_row_wins_over_the_entity_row(db: AsyncSession) -> None:
    await _create(db, scope_type="entity", owner_id=ENTITY_A, fields={"api_key": SECRET_ENTITY})
    await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})

    resolved = await resolve_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A)

    assert isinstance(resolved, ResolvedLlmCredential)
    assert resolved.source == "user"
    assert resolved.scope_type == "user"
    assert resolved.api_key == SECRET_USER
    assert resolved.fields == {"api_key": SECRET_USER}


async def test_entity_row_is_used_when_the_user_has_none(db: AsyncSession) -> None:
    await _create(db, scope_type="entity", owner_id=ENTITY_A, fields={"api_key": SECRET_ENTITY})

    resolved = await resolve_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A)

    assert resolved is not None
    assert resolved.source == "entity"
    assert resolved.api_key == SECRET_ENTITY


async def test_no_row_returns_none(db: AsyncSession) -> None:
    assert (
        await resolve_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A) is None
    )


async def test_jev_provider_resolves(db: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_CREDENTIAL_PROVIDER", "llm.jev")
    await _create(db, provider_id="llm.jev", fields={"api_key": SECRET_JEV})

    resolved = await resolve_llm_credential(db, user_id=USER_A, entity_id=None)

    assert resolved is not None
    assert resolved.provider_id == "llm.jev"
    assert resolved.api_key == SECRET_JEV


# ---------------------------------------------------------------------------
# Tenancy coupling: enforce + a bound entity
# ---------------------------------------------------------------------------


async def test_unknown_or_non_llm_provider_is_a_configuration_503(
    db: AsyncSession,
) -> None:
    with pytest.raises(HTTPException) as unknown:
        await resolve_llm_credential(
            db, user_id=USER_A, entity_id=None, provider_id="llm.nope"
        )
    assert unknown.value.status_code == 503
    assert unknown.value.detail["type"] == "llm_credential_configuration"

    with pytest.raises(HTTPException) as non_llm:
        await resolve_llm_credential(
            db, user_id=USER_A, entity_id=None, provider_id="payments.stripe"
        )
    assert non_llm.value.status_code == 503
    assert non_llm.value.detail["type"] == "llm_credential_configuration"


async def test_enforce_bound_entity_still_finds_the_user_row(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The coupling CONTRACT-KEYS-3 exists for.

    With ``ENTITY_SCOPE_MODE=enforce`` and ``ENTITY_A`` bound, an ORM lookup of
    ``IntegrationCredential`` is ANDed with ``entity_id = ENTITY_A`` and would
    hide the user row (``entity_id NULL``).  The Core user-branch select must
    still return it; without the fix this test fails.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with entity_scope(ENTITY_A):
        await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})
        await _create(
            db, scope_type="entity", owner_id=ENTITY_A, fields={"api_key": SECRET_ENTITY}
        )

        resolved = await resolve_credential(
            db, provider_id="llm.deepseek", user_id=USER_A, entity_id=ENTITY_A
        )
        assert resolved is not None
        assert resolved.source == "user"
        assert resolved.fields == {"api_key": SECRET_USER}

        narrowed = await resolve_llm_credential(
            db, user_id=USER_A, entity_id=ENTITY_A
        )
        assert narrowed is not None
        assert narrowed.source == "user"
        assert narrowed.api_key == SECRET_USER


async def test_enforce_bound_entity_keeps_filtering_the_entity_branch(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entity branch stays ORM, so a foreign entity's row stays hidden."""
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with entity_scope(ENTITY_A):
        await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})
        await _create(
            db, scope_type="entity", owner_id=ENTITY_B, fields={"api_key": SECRET_ENTITY}
        )

    with entity_scope(ENTITY_A):
        # USER_B has no user row, and ENTITY_B's row is outside the bound scope.
        assert (
            await resolve_credential(
                db, provider_id="llm.deepseek", user_id=USER_B, entity_id=ENTITY_B
            )
            is None
        )
        assert (
            await resolve_llm_credential(db, user_id=USER_B, entity_id=ENTITY_B) is None
        )

    with entity_scope(ENTITY_B):
        resolved = await resolve_llm_credential(db, user_id=USER_B, entity_id=ENTITY_B)
    assert resolved is not None
    assert resolved.source == "entity"


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------


async def test_tampered_user_row_fails_closed_without_falling_back(
    db: AsyncSession,
) -> None:
    await _create(
        db, scope_type="entity", owner_id=ENTITY_A, fields={"api_key": SECRET_ENTITY}
    )
    user_meta = await _create(
        db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER}
    )
    user_row = await db.scalar(
        select(IntegrationCredential).where(IntegrationCredential.id == user_meta.id)
    )
    assert user_row is not None
    _tamper(user_row)
    await db.commit()

    with pytest.raises(CredentialUnavailable) as service_error:
        await resolve_credential(
            db, provider_id="llm.deepseek", user_id=USER_A, entity_id=ENTITY_A
        )
    assert service_error.value.code == "vault_unavailable"
    assert SECRET_USER not in str(service_error.value)

    with pytest.raises(HTTPException) as http_error:
        await resolve_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A)
    assert http_error.value.status_code == 503
    assert http_error.value.detail["type"] == "vault_unavailable"
    assert SECRET_USER not in str(http_error.value.detail)
    assert SECRET_ENTITY not in str(http_error.value.detail)


async def test_missing_master_key_fails_closed_at_resolve(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create(
        db, scope_type="entity", owner_id=ENTITY_A, fields={"api_key": SECRET_ENTITY}
    )
    await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})
    monkeypatch.delenv("CREDENTIALS_MASTER_KEY")

    with pytest.raises(HTTPException) as http_error:
        await resolve_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A)

    assert http_error.value.status_code == 503
    assert http_error.value.detail["type"] == "vault_unavailable"
    assert SECRET_USER not in str(http_error.value.detail)


async def test_invalid_master_key_fails_closed_at_resolve(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY", "!!!not-a-base64-key!!!")

    with pytest.raises(HTTPException) as http_error:
        await resolve_llm_credential(db, user_id=USER_A, entity_id=None)

    assert http_error.value.status_code == 503
    assert http_error.value.detail["type"] == "vault_unavailable"
    assert SECRET_USER not in str(http_error.value.detail)


async def test_a_row_without_an_api_key_fails_the_override_closed(
    db: AsyncSession,
) -> None:
    credential_id = uuid.uuid4()
    cipher = CredentialCipher.from_env()
    secret = cipher.encrypt(
        {"base_url": "https://example.test"},
        credential_id=credential_id,
        provider_id="llm.deepseek",
        scope_type="user",
        owner_id=USER_A,
    )
    now = datetime.now(UTC)
    db.add(
        IntegrationCredential(
            id=credential_id,
            provider_id="llm.deepseek",
            category="llm",
            scope_type="user",
            user_id=USER_A,
            entity_id=None,
            name="default",
            ciphertext=secret.ciphertext,
            nonce=secret.nonce,
            key_version=secret.key_version,
            fingerprint=secret.fingerprint,
            field_names=list(secret.field_names),
            status="active",
            created_by=ACTOR,
            created_at=now,
            updated_at=now,
        )
    )
    await db.commit()

    resolved = await resolve_llm_credential(db, user_id=USER_A, entity_id=None)
    assert resolved is not None
    assert resolved.api_key == ""

    with pytest.raises(HTTPException) as http_error:
        async with use_llm_credential(db, user_id=USER_A, entity_id=None):
            pytest.fail("the block must not run with an empty stored key")
    assert http_error.value.status_code == 503
    assert http_error.value.detail["type"] == "vault_unavailable"


# ---------------------------------------------------------------------------
# The request-scoped override
# ---------------------------------------------------------------------------


async def test_override_is_set_inside_and_restored_after_the_block(
    db: AsyncSession,
) -> None:
    _set_config_key()
    await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})

    assert llm_config.get_api_key() == CONFIG_KEY
    assert llm_config.request_key_source() == "config"

    async with use_llm_credential(db, user_id=USER_A, entity_id=None):
        assert llm_config.get_api_key() == SECRET_USER
        assert llm_config.request_key_source() == "user"

    assert llm_config.get_api_key() == CONFIG_KEY
    assert llm_config.request_key_source() == "config"


async def test_nested_overrides_unwind_in_order(db: AsyncSession) -> None:
    _set_config_key()
    await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})
    await _create(
        db, scope_type="entity", owner_id=ENTITY_A, fields={"api_key": SECRET_ENTITY}
    )

    async with use_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A):
        assert llm_config.get_api_key() == SECRET_USER
        async with use_llm_credential(db, user_id=USER_B, entity_id=ENTITY_A):
            assert llm_config.get_api_key() == SECRET_ENTITY
            assert llm_config.request_key_source() == "entity"
        assert llm_config.get_api_key() == SECRET_USER
        assert llm_config.request_key_source() == "user"
    assert llm_config.get_api_key() == CONFIG_KEY


async def test_no_row_leaves_the_config_untouched(db: AsyncSession) -> None:
    _set_config_key()

    async with use_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A):
        assert llm_config.get_api_key() == CONFIG_KEY
        assert llm_config.request_key_source() == "config"


async def test_vault_mode_yields_without_touching_the_database(
    db: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LLM_VAULT_URL", "http://127.0.0.1:9012")
    await _create(db, scope_type="user", owner_id=USER_A, fields={"api_key": SECRET_USER})

    # ``object()`` would raise on any attribute access: vault mode must not
    # resolve, decrypt, or even look at the store.
    async with use_llm_credential(object(), user_id=USER_A, entity_id=ENTITY_A):  # type: ignore[arg-type]
        assert llm_config.get_api_key() == ""
        assert llm_config.request_key_source() == "katra-vault"


async def test_request_key_source_reports_none_without_an_override_or_config(
    db: AsyncSession,
) -> None:
    llm_config._config["api_key"] = ""
    assert llm_config.request_key_source() == "none"

    # No row and no config key is a legal state: the block still runs.
    async with use_llm_credential(db, user_id=USER_A, entity_id=ENTITY_A):
        assert llm_config.request_key_source() == "none"


# ---------------------------------------------------------------------------
# Log-safe surfaces
# ---------------------------------------------------------------------------


def test_resolved_credential_repr_redacts_the_fields() -> None:
    resolved = ResolvedLlmCredential(
        credential_id=uuid.uuid4(),
        provider_id="llm.deepseek",
        scope_type="user",
        name="default",
        fields={"api_key": SECRET_USER},
        source="user",
    )

    rendered = repr(resolved)

    assert SECRET_USER not in rendered
    assert "fields=<redacted>" in rendered


def test_request_key_tokens_repr_does_not_contain_the_key() -> None:
    tokens = llm_config.set_request_api_key(SECRET_USER, "user")
    try:
        assert SECRET_USER not in repr(tokens)
        assert SECRET_USER not in str(tokens)
    finally:
        llm_config.reset_request_api_key(tokens)
