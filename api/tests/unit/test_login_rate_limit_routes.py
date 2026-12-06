"""CWE-307 — the login route refuses before it verifies.

These tests drive the real route through FastAPI's TestClient with the
throttle seam replaced, so what is asserted is the ROUTE's contract: a
throttled caller gets 429 with ``Retry-After`` and no bcrypt work, a bad
password leaves the attempt as a failure, and a success marks it.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.login_attempt import LoginAttempt
from src.services import login_throttle
from src.services.auth_service import InvalidCredentialsError
from src.validators.auth import UserResponse


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _attempt() -> LoginAttempt:
    return LoginAttempt(
        email_hash="a" * 64,
        ip_hash="b" * 64,
        succeeded=False,
    )


def _login(client: TestClient):
    return client.post(
        "/api/v1/auth/login",
        json={"email": "user@example.com", "password": "whatever"},
    )


def test_a_throttled_attempt_is_429_before_bcrypt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _refuse(db, *, email, ip):
        raise login_throttle.LoginThrottled(42)

    authenticate = AsyncMock()
    monkeypatch.setattr(login_throttle, "enforce", _refuse)
    monkeypatch.setattr("src.routes.auth.AuthService.authenticate", authenticate)

    resp = _login(client)

    assert resp.status_code == 429
    assert resp.headers["retry-after"] == "42"
    assert "Too many login attempts" in resp.json()["detail"]
    authenticate.assert_not_awaited()


def test_a_bad_password_is_401_and_leaves_the_attempt_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    attempt = _attempt()
    success = AsyncMock()

    async def _enforce(db, *, email, ip):
        return attempt

    monkeypatch.setattr(login_throttle, "enforce", _enforce)
    monkeypatch.setattr(login_throttle, "record_success", success)
    monkeypatch.setattr(
        "src.routes.auth.AuthService.authenticate",
        AsyncMock(side_effect=InvalidCredentialsError()),
    )

    with caplog.at_level("WARNING", logger="src.routes.auth"):
        resp = _login(client)

    assert resp.status_code == 401
    success.assert_not_awaited()
    assert "login_failed" in caplog.text


def test_a_verified_login_marks_the_attempt_and_issues_a_token(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempt = _attempt()
    success = AsyncMock()
    user_id = uuid.uuid4()
    user = SimpleNamespace(id=user_id, role="viewer")
    response = UserResponse(
        id=user_id,
        email="user@example.com",
        display_name="User",
        role="viewer",
        is_active=True,
        created_at="2026-06-27T12:00:00Z",
        updated_at="2026-06-27T12:00:00Z",
    )

    async def _enforce(db, *, email, ip):
        return attempt

    monkeypatch.setattr(login_throttle, "enforce", _enforce)
    monkeypatch.setattr(login_throttle, "record_success", success)
    monkeypatch.setattr(
        "src.routes.auth.AuthService.authenticate", AsyncMock(return_value=user)
    )
    monkeypatch.setattr(
        "src.routes.auth.AuthService._user_to_response", lambda _user: response
    )
    monkeypatch.setattr(
        "src.routes.auth.create_access_token", lambda *a, **k: "signed-token"
    )

    resp = _login(client)

    assert resp.status_code == 200
    assert resp.json()["access_token"] == "signed-token"
    assert success.await_count == 1
    assert success.await_args.args[1] is attempt
