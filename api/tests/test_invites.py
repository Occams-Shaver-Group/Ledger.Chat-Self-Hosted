"""T5b invitations — token handling, single use, expiry, revocation, escalation.

These exercise the real :class:`InviteService` and the real ``UserInvite`` /
``User`` models against an in-memory SQLite database.  Only the schema is
hand-written: the production models carry PostgreSQL-only constructs
(``= ANY(ARRAY[...])``, ``now()``, ``gen_random_uuid()``), so the tables below
mirror their columns in portable SQL, exactly as ``tests/test_entity_delete.py``
does for the entity route.

Contract: ``docs/contracts/T5b-invites.md``, success criteria 2-8.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from src.models.invite import UserInvite
from src.models.user import User
from src.services import invite_service as invite_service_module
from src.services.auth_service import verify_password
from src.services.invite_service import (
    EmailAlreadyRegisteredError,
    EscalationError,
    InviteNotFoundError,
    InviteRejectedError,
    InviteService,
    hash_invite_token,
)
from src.validators.invite import InviteResponse

NOW = datetime(2026, 12, 2, 12, 0, 0, tzinfo=timezone.utc)

# ---------------------------------------------------------------------------
# The SQLite schema: the columns these two models actually use.
# ---------------------------------------------------------------------------

_SQLITE_SCHEMA: list[str] = [
    """
    CREATE TABLE users (
        id CHAR(36) PRIMARY KEY DEFAULT (gen_random_uuid()),
        email VARCHAR(255) NOT NULL UNIQUE,
        hashed_password VARCHAR(255) NOT NULL,
        display_name VARCHAR(255) NOT NULL,
        role VARCHAR(20) NOT NULL DEFAULT 'viewer',
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE user_invites (
        id CHAR(36) PRIMARY KEY DEFAULT (gen_random_uuid()),
        email VARCHAR(255) NOT NULL,
        role VARCHAR(20) NOT NULL,
        token_sha256 VARCHAR(64) NOT NULL,
        created_by CHAR(36),
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        expires_at DATETIME NOT NULL,
        accepted_at DATETIME,
        accepted_user_id CHAR(36),
        revoked_at DATETIME,
        FOREIGN KEY (created_by) REFERENCES users (id) ON DELETE SET NULL,
        FOREIGN KEY (accepted_user_id) REFERENCES users (id) ON DELETE SET NULL,
        CONSTRAINT ck_user_invites_role
            CHECK (role IN ('owner', 'admin', 'bookkeeper', 'accountant', 'viewer'))
    )
    """,
    "CREATE UNIQUE INDEX ix_user_invites_token_sha256 ON user_invites (token_sha256)",
    "CREATE INDEX ix_user_invites_email ON user_invites (email)",
]


@pytest.fixture
async def db() -> AsyncSession:
    """A real async SQLite session with just the tables invitations touch."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_gen_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_user(
    db: AsyncSession,
    role: str = "owner",
    *,
    email: str | None = None,
    is_active: bool = True,
) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email or f"{role}-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="h",
        display_name=role.title(),
        role=role,
        is_active=is_active,
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(user)
    await db.commit()
    return user


async def _invite_by_id(db: AsyncSession, invite_id) -> UserInvite:
    return await db.scalar(select(UserInvite).where(UserInvite.id == invite_id))


def _assert_rejected(exc_info: pytest.ExceptionInfo[InviteRejectedError]) -> None:
    assert exc_info.type is InviteRejectedError
    assert exc_info.value.message == InviteRejectedError.MESSAGE
    assert exc_info.value.status_code == 400


# ---------------------------------------------------------------------------
# Criterion 2 — the raw token is returned once and appears in no column
# ---------------------------------------------------------------------------


async def test_raw_token_is_never_persisted(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    invite, raw_token = await InviteService.create_invite(
        db, owner, "bookkeeper@example.com", "bookkeeper"
    )

    row = await _invite_by_id(db, invite.id)
    assert row is not None

    # The digest is what is stored, and it is the digest of the returned token.
    assert row.token_sha256 == hash_invite_token(raw_token)
    assert len(row.token_sha256) == 64
    assert raw_token != row.token_sha256

    # The raw token appears in no column of the row.
    for column in UserInvite.__table__.columns:
        value = getattr(row, column.key)
        if isinstance(value, str):
            assert raw_token not in value, f"raw token leaked into {column.key}"
            assert raw_token not in value.upper()

    # Nor in the ORM repr that a debug log would print.
    assert raw_token not in repr(row)


# ---------------------------------------------------------------------------
# Criterion 3 — accept creates the user with the invited role; second accept fails
# ---------------------------------------------------------------------------


async def test_accept_creates_the_user_with_the_invited_role(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    invite, raw_token = await InviteService.create_invite(
        db, owner, "Accountant@Example.com", "accountant"
    )
    # The address is normalised at creation so accept finds the user by it.
    assert invite.email == "accountant@example.com"

    user = await InviteService.accept_invite(
        db, raw_token, "correct horse battery", "A. Accountant"
    )

    assert user.role == "accountant"
    assert user.email == "accountant@example.com"
    assert user.display_name == "A. Accountant"
    assert user.is_active is True
    assert verify_password("correct horse battery", user.hashed_password)

    row = await _invite_by_id(db, invite.id)
    assert row.accepted_at is not None
    assert row.accepted_user_id == user.id


async def test_second_accept_of_the_same_token_fails(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    _, raw_token = await InviteService.create_invite(
        db, owner, "viewer@example.com", "viewer"
    )
    await InviteService.accept_invite(db, raw_token, "password123", "Viewer One")

    with pytest.raises(InviteRejectedError) as exc_info:
        await InviteService.accept_invite(db, raw_token, "password123", "Viewer Two")
    _assert_rejected(exc_info)

    users = (await db.execute(select(User))).scalars().all()
    assert len(users) == 2  # the owner and the one accepted invitee


# ---------------------------------------------------------------------------
# Criterion 4 — expired and revoked invites are rejected
# ---------------------------------------------------------------------------


async def test_expired_invite_is_rejected(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    invite, raw_token = await InviteService.create_invite(
        db, owner, "late@example.com", "viewer"
    )
    await db.execute(
        update(UserInvite)
        .where(UserInvite.id == invite.id)
        .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
    )
    await db.commit()

    with pytest.raises(InviteRejectedError) as exc_info:
        await InviteService.accept_invite(db, raw_token, "password123", "Late")
    _assert_rejected(exc_info)


async def test_revoked_invite_is_rejected(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    invite, raw_token = await InviteService.create_invite(
        db, owner, "revoked@example.com", "viewer"
    )
    revoked = await InviteService.revoke_invite(db, invite.id)
    assert revoked.revoked_at is not None

    with pytest.raises(InviteRejectedError) as exc_info:
        await InviteService.accept_invite(db, raw_token, "password123", "Revoked")
    _assert_rejected(exc_info)


async def test_revoke_unknown_invite_is_a_404(db: AsyncSession) -> None:
    with pytest.raises(InviteNotFoundError) as exc_info:
        await InviteService.revoke_invite(db, uuid.uuid4())
    assert exc_info.value.status_code == 404


# ---------------------------------------------------------------------------
# Criterion 5 — every accept failure is the same message and status
# ---------------------------------------------------------------------------


async def test_unknown_expired_revoked_and_used_tokens_are_indistinguishable(
    db: AsyncSession,
) -> None:
    owner = await _make_user(db, "owner")

    # expired
    expired_invite, expired_token = await InviteService.create_invite(
        db, owner, "expired@example.com", "viewer"
    )
    await db.execute(
        update(UserInvite)
        .where(UserInvite.id == expired_invite.id)
        .values(expires_at=datetime.now(timezone.utc) - timedelta(days=1))
    )
    await db.commit()

    # revoked
    revoked_invite, revoked_token = await InviteService.create_invite(
        db, owner, "revoked2@example.com", "viewer"
    )
    await InviteService.revoke_invite(db, revoked_invite.id)

    # used
    _used_invite, used_token = await InviteService.create_invite(
        db, owner, "used@example.com", "viewer"
    )
    await InviteService.accept_invite(db, used_token, "password123", "Used")

    failures = []
    for token in ("not-a-real-token", "", expired_token, revoked_token, used_token):
        with pytest.raises(InviteRejectedError) as exc_info:
            await InviteService.accept_invite(db, token, "password123", "Nobody")
        failures.append((exc_info.value.message, exc_info.value.status_code))

    assert len(set(failures)) == 1, failures
    assert failures[0] == (InviteRejectedError.MESSAGE, 400)


async def test_accept_refuses_an_invite_whose_email_became_a_user(
    db: AsyncSession,
) -> None:
    owner = await _make_user(db, "owner")
    _, raw_token = await InviteService.create_invite(
        db, owner, "raced@example.com", "viewer"
    )
    # Someone registers the address before the invite is redeemed.
    await _make_user(db, "viewer", email="raced@example.com")

    with pytest.raises(InviteRejectedError) as exc_info:
        await InviteService.accept_invite(db, raw_token, "password123", "Raced")
    _assert_rejected(exc_info)


# ---------------------------------------------------------------------------
# Criterion 6 — escalation guard
# ---------------------------------------------------------------------------


async def test_admin_cannot_create_owner_or_admin_invites(db: AsyncSession) -> None:
    admin = await _make_user(db, "admin")

    for role in ("owner", "admin"):
        with pytest.raises(EscalationError) as exc_info:
            await InviteService.create_invite(db, admin, f"{role}@example.com", role)
        assert exc_info.value.status_code == 403

    invites = (await db.execute(select(UserInvite))).scalars().all()
    assert invites == [], "a refused invite must not leave a row"


async def test_owner_can_create_admin_but_not_owner(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")

    invite, raw_token = await InviteService.create_invite(
        db, owner, "newadmin@example.com", "admin"
    )
    assert invite.role == "admin"
    assert raw_token

    with pytest.raises(EscalationError) as exc_info:
        await InviteService.create_invite(db, owner, "peer@example.com", "owner")
    assert exc_info.value.status_code == 403


async def test_bookkeeper_cannot_create_any_invite(db: AsyncSession) -> None:
    bookkeeper = await _make_user(db, "bookkeeper")

    with pytest.raises(EscalationError) as exc_info:
        await InviteService.create_invite(
            db, bookkeeper, "someone@example.com", "viewer"
        )
    assert exc_info.value.status_code == 403


# ---------------------------------------------------------------------------
# Criterion 6b — one role hierarchy: the guard reads the map the gate uses
# ---------------------------------------------------------------------------


def test_the_guard_has_no_second_role_ranking() -> None:
    """The service holds no ranking of its own; it holds the one definition."""
    from src.middleware.auth import ROLE_HIERARCHY

    assert not hasattr(invite_service_module, "ROLE_RANK"), (
        "a second role-order map has reappeared; it will drift from ROLE_HIERARCHY"
    )
    assert invite_service_module.ROLE_HIERARCHY is ROLE_HIERARCHY


def test_the_guard_follows_the_shared_hierarchy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Re-rank a role at the single definition and the guard's verdict flips."""
    from src.middleware import auth as auth_middleware

    admin = SimpleNamespace(role="admin")

    # Real values: admin(3) outranks accountant(2), so the grant is allowed.
    InviteService.assert_may_grant(admin, "accountant")

    # Promote accountant above admin by editing THE map; the guard must follow.
    monkeypatch.setitem(auth_middleware.ROLE_HIERARCHY, "accountant", 9)
    with pytest.raises(EscalationError):
        InviteService.assert_may_grant(admin, "accountant")


def test_the_guard_uses_the_real_hierarchy_values() -> None:
    """Criterion 6 restated against the shared map's actual numbers."""
    from src.middleware.auth import ROLE_HIERARCHY

    assert (ROLE_HIERARCHY["owner"], ROLE_HIERARCHY["admin"]) == (4, 3)

    admin = SimpleNamespace(role="admin")
    for role in ("admin", "owner"):
        with pytest.raises(EscalationError):
            InviteService.assert_may_grant(admin, role)

    owner = SimpleNamespace(role="owner")
    InviteService.assert_may_grant(owner, "admin")
    with pytest.raises(EscalationError):
        InviteService.assert_may_grant(owner, "owner")


# ---------------------------------------------------------------------------
# Criterion 7 — an address that already has an active user is refused (409)
# ---------------------------------------------------------------------------


async def test_invite_for_an_existing_active_email_is_rejected(
    db: AsyncSession,
) -> None:
    owner = await _make_user(db, "owner")
    await _make_user(db, "viewer", email="Taken@Example.com")

    with pytest.raises(EmailAlreadyRegisteredError) as exc_info:
        await InviteService.create_invite(db, owner, "taken@example.com", "viewer")
    assert exc_info.value.status_code == 409


async def test_invite_for_an_inactive_email_is_allowed(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    await _make_user(db, "viewer", email="gone@example.com", is_active=False)

    invite, _ = await InviteService.create_invite(
        db, owner, "gone@example.com", "viewer"
    )
    assert invite.email == "gone@example.com"


# ---------------------------------------------------------------------------
# Criterion 8 — listing never returns a token or a hash
# ---------------------------------------------------------------------------


async def test_listing_returns_no_token_and_no_hash(db: AsyncSession) -> None:
    owner = await _make_user(db, "owner")
    invite_a, token_a = await InviteService.create_invite(
        db, owner, "a@example.com", "viewer"
    )
    invite_b, token_b = await InviteService.create_invite(
        db, owner, "b@example.com", "bookkeeper"
    )

    rows = await InviteService.list_invites(db)
    assert {row.id for row in rows} == {invite_a.id, invite_b.id}

    payload = [InviteResponse.model_validate(row).model_dump() for row in rows]
    serialised = json.dumps(payload, default=str)
    for secret in (token_a, token_b, invite_a.token_sha256, invite_b.token_sha256):
        assert secret not in serialised
    for entry in payload:
        assert "token" not in entry
        assert "token_sha256" not in entry

    # Accepted and revoked invites are not "pending", so they leave the listing.
    await InviteService.accept_invite(db, token_a, "password123", "A")
    await InviteService.revoke_invite(db, invite_b.id)
    assert await InviteService.list_invites(db) == []
