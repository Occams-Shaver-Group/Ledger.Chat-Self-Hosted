"""SEC-F6 — a role may only be granted, or a user modified, below your own.

`PATCH /users/{id}` and `POST /register` both required only
``require_role("owner","admin")``, which answers "may this person administer
accounts?", not "may this person grant THIS role?". The service applied
whatever role the payload named, so an admin could promote themselves to
owner, disable the owner, or register an owner they could not be given.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.middleware.auth import outranks
from src.models.user import User
from src.services.auth_service import (
    BOOTSTRAP_LOCK_KEY,
    AuthService,
    BootstrapClosedError,
    RoleEscalationError,
)
from src.validators.auth import UserCreate, UserUpdate
from tests.conftest import NOW


def _actor(role: str = "admin", ident=None) -> SimpleNamespace:
    return SimpleNamespace(id=ident or uuid.uuid4(), role=role)


def _subject(role: str = "viewer", ident=None) -> User:
    return User(
        id=ident or uuid.uuid4(),
        email=f"{role}@example.com",
        hashed_password="h",
        display_name=role.title(),
        role=role,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _db_for(subject: User | None) -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = subject
    db.execute.return_value = result
    return db


# ---------------------------------------------------------------------------
# The one ranking rule
# ---------------------------------------------------------------------------


def test_outranks_is_strict() -> None:
    assert outranks("owner", "admin")
    assert outranks("admin", "bookkeeper")
    assert not outranks("admin", "admin")
    assert not outranks("admin", "owner")
    assert not outranks("ghost", "viewer")


@pytest.mark.parametrize("role", ["viewer", "bookkeeper", "accountant"])
def test_an_admin_may_grant_below_its_own(role: str) -> None:
    AuthService.assert_may_grant(_actor("admin"), role)


@pytest.mark.parametrize("role", ["admin", "owner"])
def test_an_admin_may_not_grant_at_or_above_its_own(role: str) -> None:
    with pytest.raises(RoleEscalationError):
        AuthService.assert_may_grant(_actor("admin"), role)


def test_an_owner_may_grant_admin_but_not_a_second_owner() -> None:
    AuthService.assert_may_grant(_actor("owner"), "admin")
    with pytest.raises(RoleEscalationError):
        AuthService.assert_may_grant(_actor("owner"), "owner")


# ---------------------------------------------------------------------------
# The escalation doors that were open
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_cannot_promote_self_to_owner() -> None:
    admin = _actor("admin")
    subject = _subject("admin", ident=admin.id)
    db = _db_for(subject)

    with pytest.raises(RoleEscalationError):
        await AuthService.update_user(
            db, subject.id, UserUpdate(role="owner"), actor=admin
        )

    assert subject.role == "admin"


@pytest.mark.asyncio
async def test_an_admin_cannot_disable_the_owner() -> None:
    admin = _actor("admin")
    owner = _subject("owner")
    db = _db_for(owner)

    with pytest.raises(RoleEscalationError):
        await AuthService.update_user(
            db, owner.id, UserUpdate(is_active=False), actor=admin
        )

    assert owner.is_active is True


@pytest.mark.asyncio
async def test_an_admin_cannot_modify_a_peer_admin() -> None:
    admin = _actor("admin")
    peer = _subject("admin")
    db = _db_for(peer)

    with pytest.raises(RoleEscalationError):
        await AuthService.update_user(
            db, peer.id, UserUpdate(display_name="Renamed"), actor=admin
        )


@pytest.mark.asyncio
async def test_an_admin_may_edit_a_user_below_its_own() -> None:
    admin = _actor("admin")
    bookkeeper = _subject("bookkeeper")
    db = _db_for(bookkeeper)

    result = await AuthService.update_user(
        db, bookkeeper.id, UserUpdate(display_name="Renamed"), actor=admin
    )

    assert result.display_name == "Renamed"


@pytest.mark.asyncio
async def test_an_admin_cannot_register_an_owner() -> None:
    admin = _actor("admin")
    data = UserCreate(
        email="new@example.com",
        password="Correct-Horse-Battery-9!",
        display_name="New",
        role="owner",
    )

    with pytest.raises(RoleEscalationError):
        await AuthService.create_user(_db_for(None), data, actor=admin)


@pytest.mark.asyncio
async def test_an_admin_may_register_a_bookkeeper(monkeypatch) -> None:
    inserted: dict = {}

    async def _insert(db, data):
        inserted.update(data.model_dump())
        return SimpleNamespace(role=data.role)

    monkeypatch.setattr(AuthService, "_insert_user", _insert)
    data = UserCreate(
        email="new@example.com",
        password="Correct-Horse-Battery-9!",
        display_name="New",
        role="bookkeeper",
    )

    result = await AuthService.create_user(
        _db_for(None), data, actor=_actor("admin")
    )

    assert result.role == "bookkeeper"
    assert inserted["role"] == "bookkeeper"


# ---------------------------------------------------------------------------
# The bootstrap is the only owner-minting door, and it is fenced
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bootstrap_is_closed_once_a_user_exists() -> None:
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=1)
    data = UserCreate(
        email="owner@example.com",
        password="Correct-Horse-Battery-9!",
        display_name="Owner",
        role="viewer",
    )

    with pytest.raises(BootstrapClosedError):
        await AuthService.bootstrap_first_user(db, data)


@pytest.mark.asyncio
async def test_bootstrap_forces_the_owner_role(monkeypatch) -> None:
    captured: dict = {}

    async def _insert(db, data):
        captured.update(data.model_dump())
        return data

    monkeypatch.setattr(AuthService, "_insert_user", _insert)
    db = AsyncMock()
    db.scalar = AsyncMock(return_value=0)
    data = UserCreate(
        email="owner@example.com",
        password="Correct-Horse-Battery-9!",
        display_name="Owner",
        role="viewer",
    )

    await AuthService.bootstrap_first_user(db, data)

    assert captured["role"] == "owner"


# ---------------------------------------------------------------------------
# H6 (2026-12-06) — the count-then-insert is atomic
#
# Before this, ``bootstrap_first_user`` counted users and inserted in
# separate statements with no lock. Two concurrent first registrations both
# saw zero users and both committed an owner row; the only unique constraint
# is on email, so nothing stopped the second.
# ---------------------------------------------------------------------------


class _LockedBootstrapSession:
    """A session that refuses to be counted before the bootstrap lock.

    The fake enforces the property the fix buys: the advisory lock is taken
    by an ``execute`` *before* the count, not after it (which would be no
    fence at all), and the SQL is transaction-scoped so a failed request
    cannot leak it.
    """

    def __init__(self, total: int = 0) -> None:
        self.total = total
        self.lock_held = False
        self.lock_sql: str | None = None
        self.sequence: list[str] = []

    async def execute(self, statement, parameters=None):
        sql = str(statement)
        assert "pg_advisory_xact_lock" in sql, sql
        assert "pg_advisory_lock" not in sql, (
            "a session-scoped lock outlives a failed bootstrap"
        )
        assert parameters == {"key": BOOTSTRAP_LOCK_KEY}
        self.lock_held = True
        self.lock_sql = sql
        self.sequence.append("lock")

    async def scalar(self, statement):
        assert self.lock_held, "counted users before taking the bootstrap lock"
        self.sequence.append("count")
        return self.total


@pytest.mark.asyncio
async def test_bootstrap_takes_the_lock_before_counting(monkeypatch) -> None:
    inserted: dict = {}

    async def _insert(db, data):
        inserted.update(data.model_dump())
        return SimpleNamespace(role=data.role)

    monkeypatch.setattr(AuthService, "_insert_user", _insert)
    db = _LockedBootstrapSession(total=0)
    data = UserCreate(
        email="owner@example.com",
        password="Correct-Horse-Battery-9!",
        display_name="Owner",
        role="viewer",
    )

    await AuthService.bootstrap_first_user(db, data)

    assert db.sequence == ["lock", "count"]
    assert inserted["role"] == "owner"


@pytest.mark.asyncio
async def test_bootstrap_closes_under_the_lock_when_a_user_appeared() -> None:
    """The second concurrent bootstrap counts the first owner and refuses."""
    db = _LockedBootstrapSession(total=1)
    data = UserCreate(
        email="owner@example.com",
        password="Correct-Horse-Battery-9!",
        display_name="Owner",
        role="viewer",
    )

    with pytest.raises(BootstrapClosedError):
        await AuthService.bootstrap_first_user(db, data)

    assert db.sequence == ["lock", "count"]


@pytest.mark.asyncio
async def test_an_owner_cannot_deactivate_a_peer_owner() -> None:
    owner = _actor("owner")
    peer = _subject("owner")
    db = _db_for(peer)

    with pytest.raises(RoleEscalationError):
        await AuthService.deactivate_user(db, peer.id, actor=owner)
