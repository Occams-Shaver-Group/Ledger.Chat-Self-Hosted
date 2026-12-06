"""CWE-307 — the login throttle's SQL against a REAL Postgres.

Skipped unless ``LOGIN_THROTTLE_TEST_DATABASE_URL`` names a scratch database.
The fixture creates only ``login_attempts`` and clears it around each test, so
the file can share the scratch database with the rest of the integration
suite.

    LOGIN_THROTTLE_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_login_throttle_pg.py -q

No mocks: the tests prove the per-account window, the reset on success, the
per-caller window, retention pruning, and that only digests are stored.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.login_attempt import LoginAttempt
from src.services import login_throttle as svc

URL = os.environ.get("LOGIN_THROTTLE_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="LOGIN_THROTTLE_TEST_DATABASE_URL is not set (needs a scratch Postgres)",
)


@pytest_asyncio.fixture
async def db():
    """A session on the scratch DB with the attempt table empty."""
    engine = create_async_engine(URL)
    async with engine.begin() as conn:
        await conn.run_sync(LoginAttempt.__table__.create, checkfirst=True)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        await session.execute(delete(LoginAttempt))
        await session.commit()
        try:
            yield session
        finally:
            await session.execute(delete(LoginAttempt))
            await session.commit()
    await engine.dispose()


@pytest.mark.asyncio
async def test_the_account_window_allows_its_limit_then_refuses(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", "3")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_IP", "100")

    for i in range(3):
        await svc.enforce(db, email="victim@example.com", ip=f"198.51.100.{i + 1}")

    with pytest.raises(svc.LoginThrottled) as exc:
        await svc.enforce(db, email="victim@example.com", ip="198.51.100.99")

    assert 0 < exc.value.retry_after <= 900


@pytest.mark.asyncio
async def test_the_account_key_is_case_and_space_insensitive(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", "2")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_IP", "100")

    await svc.enforce(db, email="Victim@Example.com", ip="198.51.100.1")
    await svc.enforce(db, email=" victim@example.com ", ip="198.51.100.2")

    with pytest.raises(svc.LoginThrottled):
        await svc.enforce(db, email="VICTIM@EXAMPLE.COM", ip="198.51.100.3")


@pytest.mark.asyncio
async def test_a_success_resets_the_account_window(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", "3")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_IP", "100")

    for i in range(2):
        await svc.enforce(db, email="user@example.com", ip=f"198.51.100.{i + 1}")

    success = await svc.enforce(db, email="user@example.com", ip="198.51.100.9")
    await svc.record_success(db, success)

    # The success is the boundary: three fresh attempts are available again.
    for i in range(3):
        await svc.enforce(db, email="user@example.com", ip=f"198.51.100.{i + 20}")

    with pytest.raises(svc.LoginThrottled):
        await svc.enforce(db, email="user@example.com", ip="198.51.100.99")


@pytest.mark.asyncio
async def test_the_caller_window_is_per_ip_across_accounts(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", "100")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_IP", "2")

    await svc.enforce(db, email="a@example.com", ip="203.0.113.7")
    await svc.enforce(db, email="b@example.com", ip="203.0.113.7")

    with pytest.raises(svc.LoginThrottled):
        await svc.enforce(db, email="c@example.com", ip="203.0.113.7")


@pytest.mark.asyncio
async def test_attempts_outside_the_window_stop_counting(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", "1")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_IP", "100")
    monkeypatch.setenv("LOGIN_ATTEMPT_WINDOW_SECONDS", "60")

    await svc.enforce(db, email="old@example.com", ip="203.0.113.8")
    with pytest.raises(svc.LoginThrottled):
        await svc.enforce(db, email="old@example.com", ip="203.0.113.8")

    await db.execute(
        update(LoginAttempt)
        .where(LoginAttempt.email_hash == svc.email_hash("old@example.com"))
        .values(created_at=datetime.now(timezone.utc) - timedelta(seconds=180))
    )
    await db.commit()

    await svc.enforce(db, email="old@example.com", ip="203.0.113.8")


@pytest.mark.asyncio
async def test_only_digests_are_stored(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_ACCOUNT", "10")
    monkeypatch.setenv("LOGIN_MAX_ATTEMPTS_PER_IP", "10")

    await svc.enforce(db, email="secret.person@example.com", ip="203.0.113.55")

    rows = (await db.execute(select(LoginAttempt))).scalars().all()
    assert len(rows) == 1
    row = rows[0]
    assert row.email_hash == svc.email_hash("secret.person@example.com")
    assert "secret.person" not in row.email_hash
    assert row.ip_hash == svc.ip_hash("203.0.113.55")
    assert "203.0.113.55" not in (row.ip_hash or "")
    assert row.succeeded is False


@pytest.mark.asyncio
async def test_retention_prunes_rows_older_than_the_window(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOGIN_ATTEMPT_RETENTION_DAYS", "1")

    await svc.enforce(db, email="ancient@example.com", ip="203.0.113.60")
    await db.execute(
        update(LoginAttempt).values(
            created_at=datetime.now(timezone.utc) - timedelta(days=2)
        )
    )
    await db.commit()

    await svc.enforce(db, email="fresh@example.com", ip="203.0.113.61")

    remaining = (await db.execute(select(LoginAttempt))).scalars().all()
    assert [r.email_hash for r in remaining] == [
        svc.email_hash("fresh@example.com")
    ]
