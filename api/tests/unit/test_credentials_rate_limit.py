"""CONTRACT KEYS-5 — the per-actor credential write rate limit.

The budget is durable and needs no new infrastructure: it is the existing
``integration_credential_audit`` table, counted per actor over the last hour.
These tests use the real in-memory SQLite schema from
``credential_api_support`` because the property under test is a storage fact —
a refused write must leave neither a credential nor an audit row — that a
mock would only pretend to have.

Six properties, one per contract bullet: the create budget, every other write
verb (and the idempotent revoke that is not one), the unlimited system
caller, the route's 429 contract, the env parsing, and per-actor isolation.
"""

# The ``api`` fixture is imported into this module so pytest discovers it; a
# test's ``api`` parameter is then the same name, which ruff reads as a
# redefinition. That is the pytest idiom, not a bug.
# ruff: noqa: F811

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from src.models.credential import IntegrationCredentialAudit
from src.services.credential_service import (
    CredentialRateLimited,
    _write_limit_per_hour,
    create_credential,
    revoke_credential,
    rotate_credential,
)
from tests.unit.credential_api_support import (
    USER_A,
    USER_B,
    api,  # noqa: F401 -- imported so pytest discovers the fixture
    assert_no_secret,
    make_user,
)

BASE = "/api/v1/admin/credentials"
USER_URL = f"{BASE}/user"

SECRET_ONE = "sk-test-rate-secret-00000000001"
SECRET_TWO = "sk-test-rate-secret-00000000002"
SECRET_THREE = "sk-test-rate-secret-00000000003"
SECRET_FOUR = "sk-test-rate-secret-00000000004"


def _payload(name: str, secret: str) -> dict:
    return {
        "provider_id": "llm.deepseek",
        "name": name,
        "fields": {"api_key": secret},
    }


async def _create(
    session,
    *,
    name: str = "default",
    secret: str = SECRET_ONE,
    owner=USER_A,
    actor=USER_A,
):
    return await create_credential(
        session,
        provider_id="llm.deepseek",
        scope_type="user",
        owner_id=owner,
        name=name,
        fields={"api_key": secret},
        actor_id=actor,
    )


async def _audit_count(api) -> int:
    async with api.factory() as session:
        count = await session.scalar(
            select(func.count()).select_from(IntegrationCredentialAudit)
        )
    return int(count or 0)


# ---------------------------------------------------------------------------
# 1. The create budget
# ---------------------------------------------------------------------------


async def test_two_creates_succeed_and_the_third_is_refused(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "2")

    async with api.factory() as session:
        await _create(session, name="one", secret=SECRET_ONE)
        await _create(session, name="two", secret=SECRET_TWO)
        with pytest.raises(CredentialRateLimited) as raised:
            await _create(session, name="three", secret=SECRET_THREE)

    assert raised.value.code == "rate_limited"
    assert raised.value.status_code == 429
    # The refused write inserted nothing: no credential, no audit row.
    assert await api.credential_count() == 2
    assert await _audit_count(api) == 2


# ---------------------------------------------------------------------------
# 2. Rotate and revoke spend a slot; an idempotent revoke does not
# ---------------------------------------------------------------------------


async def test_rotate_and_revoke_count_while_an_idempotent_revoke_does_not(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "4")

    async with api.factory() as session:
        meta = await _create(session, name="default", secret=SECRET_ONE)
        await rotate_credential(
            session,
            credential_id=meta.id,
            scope_type="user",
            owner_id=USER_A,
            fields={"api_key": SECRET_TWO},
            actor_id=USER_A,
        )
        await revoke_credential(
            session,
            credential_id=meta.id,
            scope_type="user",
            owner_id=USER_A,
            actor_id=USER_A,
        )
        # The row is already revoked: this returns metadata and writes nothing,
        # so the fourth slot is still available.
        again = await revoke_credential(
            session,
            credential_id=meta.id,
            scope_type="user",
            owner_id=USER_A,
            actor_id=USER_A,
        )
        assert again.status == "revoked"

        replacement = await _create(session, name="replacement", secret=SECRET_THREE)
        assert replacement.status == "active"

        with pytest.raises(CredentialRateLimited):
            await _create(session, name="over-budget", secret=SECRET_FOUR)

    # created + rotated + revoked = 3 rows; the idempotent revoke added none,
    # the replacement made 4.
    assert await _audit_count(api) == 4
    assert await api.credential_count() == 2


# ---------------------------------------------------------------------------
# 3. A system caller with no actor is not limited
# ---------------------------------------------------------------------------


async def test_a_system_caller_with_no_actor_is_not_limited(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "1")

    async with api.factory() as session:
        for index, secret in enumerate((SECRET_ONE, SECRET_TWO, SECRET_THREE)):
            meta = await _create(
                session,
                name=f"system-{index}",
                secret=secret,
                actor=None,
            )
            assert meta.created_by is None

    assert await api.credential_count() == 3


# ---------------------------------------------------------------------------
# 4. The route contract: 429, Retry-After, typed detail, nothing stored
# ---------------------------------------------------------------------------


async def test_the_route_returns_429_with_retry_after(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "2")
    api.set_user(make_user(USER_A, "owner"))

    for name, secret in (("one", SECRET_ONE), ("two", SECRET_TWO)):
        response = await api.client.post(USER_URL, json=_payload(name, secret))
        assert response.status_code == 201

    refused = await api.client.post(
        USER_URL, json=_payload("three", SECRET_THREE)
    )

    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "3600"
    detail = refused.json()["detail"]
    assert detail["type"] == "rate_limited"
    assert detail["field"] is None
    assert isinstance(detail["message"], str) and detail["message"]
    # No secret and no actor id may appear in the refusal.
    assert str(USER_A) not in refused.text
    assert_no_secret(refused, SECRET_ONE, SECRET_TWO, SECRET_THREE)
    # The third write stored nothing.
    assert await api.credential_count() == 2
    assert await _audit_count(api) == 2


# ---------------------------------------------------------------------------
# 5. Environment parsing: invalid -> 30, below 1 -> 1
# ---------------------------------------------------------------------------


def test_an_invalid_limit_falls_back_to_thirty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "not-a-number")
    assert _write_limit_per_hour() == 30


def test_an_unset_limit_defaults_to_thirty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", raising=False)
    assert _write_limit_per_hour() == 30


def test_a_limit_below_one_is_clamped_to_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for raw in ("0", "-9"):
        monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", raw)
        assert _write_limit_per_hour() == 1, raw


async def test_a_zero_limit_means_one_write_not_unlimited(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "0")

    async with api.factory() as session:
        await _create(session, name="only", secret=SECRET_ONE)
        with pytest.raises(CredentialRateLimited):
            await _create(session, name="second", secret=SECRET_TWO)


# ---------------------------------------------------------------------------
# 6. Actors have independent budgets
# ---------------------------------------------------------------------------


async def test_each_actor_has_an_independent_budget(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "1")

    async with api.factory() as session:
        await _create(
            session, name="a", secret=SECRET_ONE, owner=USER_A, actor=USER_A
        )
        with pytest.raises(CredentialRateLimited):
            await _create(
                session, name="a2", secret=SECRET_TWO, owner=USER_A, actor=USER_A
            )
        # A different actor still has their whole budget.
        other = await _create(
            session, name="b", secret=SECRET_THREE, owner=USER_B, actor=USER_B
        )
        assert other.created_by == USER_B

    assert await api.credential_count() == 2


# ---------------------------------------------------------------------------
# The window is the last hour, not all time
# ---------------------------------------------------------------------------


async def test_an_audit_row_older_than_an_hour_does_not_count(
    api, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CREDENTIAL_WRITE_LIMIT_PER_HOUR", "1")

    async with api.factory() as session:
        await _create(session, name="old", secret=SECRET_ONE)
        audit = await session.scalar(select(IntegrationCredentialAudit))
        assert audit is not None
        audit.created_at = datetime.now(UTC) - timedelta(hours=2)
        await session.commit()

        fresh = await _create(session, name="fresh", secret=SECRET_TWO)
        assert fresh.status == "active"
