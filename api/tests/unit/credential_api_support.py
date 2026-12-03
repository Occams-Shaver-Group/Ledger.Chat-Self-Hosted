"""Shared ASGI + in-memory SQLite harness for the CONTRACT-KEYS-2 route tests.

WHY A SUPPORT MODULE
--------------------
The route tests need four things that are easy to get subtly wrong: the exact
SQLite shape of F1's two tables (plus the ``users``/``entities`` the foreign
keys mention), one engine shared by every request in a test, dependency
overrides that are always restored, and a way to read the stored row *behind*
the API without tripping the entity-scope listener.

The override dance is the important part.  ``get_db`` yields a session per
request from a single ``StaticPool`` engine, so a request's commit is visible
to the next request and to the assertions in the test.  ``get_current_user``
is swapped for a mutable holder: a test changes the caller between requests to
prove isolation, and the fixture restores whatever the suite-wide conftest had
installed.

Helpers that touch stored rows run inside ``entity_scope(...)``: once the
tests arm ``ENTITY_SCOPE_MODE=enforce``, ``IntegrationCredential`` is treated
as entity-scoped because it carries an ``entity_id`` column, and an assertion
query with no bound entity would raise before it read anything.
"""

from __future__ import annotations

import base64
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, cast

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.credential import IntegrationCredential, IntegrationCredentialAudit
from src.models.user import User
from src.services.credential_service import ResolvedCredential, resolve_credential
from src.tenancy.scope_enforcement import entity_scope

#: Fixed key material: the AAD binds rows to ids, not to this value, and a
#: constant key keeps a failure reproducible.
MASTER_KEY = bytes(range(32))

USER_A = uuid.UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
USER_B = uuid.UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
VIEWER_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
ACCOUNTANT_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
ADMIN_ID = uuid.UUID("33333333-3333-4333-8333-333333333333")
OWNER_ID = uuid.UUID("44444444-4444-4444-8444-444444444444")
ENTITY_A = uuid.UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
ENTITY_B = uuid.UUID("dddddddd-dddd-4ddd-8ddd-dddddddddddd")

#: The same physical schema migration 065 creates, expressed for SQLite.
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


def make_user(user_id: uuid.UUID, role: str = "owner") -> User:
    """A User good enough for the auth dependency; it is never persisted."""
    return User(
        id=user_id,
        email=f"{user_id}@example.test",
        hashed_password="x",
        display_name=f"{role} user",
        role=role,
        is_active=True,
    )


def entity_headers(entity_id: uuid.UUID) -> dict[str, str]:
    return {"X-Entity-Id": str(entity_id)}


class _Missing:
    """Sentinel: distinguish "no override" from an override of ``None``."""


_MISSING = _Missing()


def _restore(key: Any, previous: Any) -> None:
    if isinstance(previous, _Missing):
        app.dependency_overrides.pop(key, None)
    else:
        app.dependency_overrides[key] = previous


@dataclass
class _State:
    user: User


@dataclass
class CredentialApi:
    """The running app plus the knobs a test needs."""

    client: AsyncClient
    state: _State
    factory: async_sessionmaker[AsyncSession]

    def set_user(self, user: User) -> None:
        self.state.user = user

    def as_role(self, role: str) -> User:
        user = make_user(uuid.uuid4(), role)
        self.state.user = user
        return user

    @contextmanager
    def anonymous(self) -> Iterator[None]:
        """Drop the auth override so the real 401 path runs (no token is sent)."""
        previous = app.dependency_overrides.pop(get_current_user, _MISSING)
        try:
            yield
        finally:
            _restore(get_current_user, previous)

    async def credential_row(
        self, credential_id: uuid.UUID, *, entity_id: uuid.UUID | None = None
    ) -> IntegrationCredential | None:
        with entity_scope(entity_id):
            async with self.factory() as session:
                return await session.scalar(
                    select(IntegrationCredential).where(
                        IntegrationCredential.id == credential_id
                    )
                )

    async def credential_count(self, *, entity_id: uuid.UUID | None = None) -> int:
        with entity_scope(entity_id):
            async with self.factory() as session:
                count = await session.scalar(
                    select(func.count()).select_from(IntegrationCredential)
                )
        return int(count or 0)

    async def audit_count_for(self, credential_id: uuid.UUID) -> int:
        async with self.factory() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(IntegrationCredentialAudit)
                .where(IntegrationCredentialAudit.credential_id == credential_id)
            )
        return int(count or 0)

    async def resolve(
        self,
        provider_id: str,
        *,
        user_id: uuid.UUID | None = None,
        entity_id: uuid.UUID | None = None,
    ) -> ResolvedCredential | None:
        with entity_scope(entity_id):
            async with self.factory() as session:
                return await resolve_credential(
                    session,
                    provider_id=provider_id,
                    user_id=user_id,
                    entity_id=entity_id,
                )


@pytest.fixture
async def api(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CredentialApi]:
    """A fresh schema, a complete master key, and a logged-in owner by default."""
    monkeypatch.setenv(
        "CREDENTIALS_MASTER_KEY", base64.b64encode(MASTER_KEY).decode("ascii")
    )
    monkeypatch.setenv("CREDENTIALS_MASTER_KEY_ID", "v1")
    # The route file must work with the switch in its shipping default; tests
    # that exercise the binding arm it themselves.
    monkeypatch.delenv("ENTITY_SCOPE_MODE", raising=False)
    monkeypatch.delenv("PERMISSION_MODE", raising=False)

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    state = _State(user=make_user(OWNER_ID, "owner"))

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    previous_user = app.dependency_overrides.get(get_current_user, _MISSING)
    previous_db = app.dependency_overrides.get(get_db, _MISSING)
    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_current_user] = lambda: state.user

    transport = ASGITransport(app=app)
    client = AsyncClient(transport=transport, base_url="http://testserver")
    harness = CredentialApi(client=client, state=state, factory=factory)
    try:
        yield harness
    finally:
        await client.aclose()
        await engine.dispose()
        _restore(get_db, previous_db)
        _restore(get_current_user, previous_user)


def assert_no_secret(response: Any, *secrets: str) -> None:
    """No field value, ciphertext or nonce may appear anywhere in a response.

    A failure deliberately does *not* render the offending value: a test
    output is one of the places the contract forbids a secret to appear in.
    """
    body = cast(str, response.text)
    for _secret in secrets:
        if _secret in body:
            pytest.fail(
                "a field value leaked into a response "
                f"(status={response.status_code}, "
                f"content-type={response.headers.get('content-type')!r})"
            )
    lowered = body.lower()
    assert "ciphertext" not in lowered
    assert "nonce" not in lowered


__all__ = [
    "ACCOUNTANT_ID",
    "ADMIN_ID",
    "ENTITY_A",
    "ENTITY_B",
    "MASTER_KEY",
    "OWNER_ID",
    "USER_A",
    "USER_B",
    "VIEWER_ID",
    "CredentialApi",
    "api",
    "assert_no_secret",
    "entity_headers",
    "make_user",
]
