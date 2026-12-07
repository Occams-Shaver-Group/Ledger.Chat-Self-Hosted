"""Third-round auth hardening: password policy, bootstrap token, HMAC salt.

These are the controls that stood between a fresh internet-facing deployment
and its first caller, and between a leaked ``login_attempts`` table and the
addresses that produced it.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.index import app
from src.services import login_throttle
from src.validators.auth import UserCreate


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _user(**overrides) -> UserCreate:
    values = {
        "email": "owner@example.com",
        "password": "Correct-Horse-Battery-9!",
        "display_name": "Owner",
        "role": "owner",
    }
    values.update(overrides)
    return UserCreate(**values)


@pytest.mark.parametrize(
    "password",
    [
        "password123",
        "123456789012",
        "aaaaaaaaaaaa",
        "Owner-Password-1!",
        "correcthorsebattery",
    ],
)
def test_guessable_passwords_are_refused(password: str) -> None:
    with pytest.raises(ValidationError):
        _user(password=password)


def test_a_strong_password_is_accepted() -> None:
    assert _user().password == "Correct-Horse-Battery-9!"


def test_first_user_bootstrap_requires_the_setup_token(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.delenv("SETUP_TOKEN", raising=False)
    app.dependency_overrides.clear()
    from src.config.database import get_db

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=0)
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        response = client.post(
            "/api/v1/auth/register",
            json={
                "email": "owner@example.com",
                "password": "Correct-Horse-Battery-9!",
                "display_name": "Owner",
                "role": "owner",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert "SETUP_TOKEN" in response.json()["detail"]


def test_the_setup_token_must_match(
    client: TestClient, monkeypatch
) -> None:
    monkeypatch.setenv("SETUP_TOKEN", "the-one-time-secret")
    app.dependency_overrides.clear()
    from src.config.database import get_db

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=0)
    app.dependency_overrides[get_db] = lambda: mock_db
    try:
        response = client.post(
            "/api/v1/auth/register",
            headers={"X-Setup-Token": "wrong"},
            json={
                "email": "owner@example.com",
                "password": "Correct-Horse-Battery-9!",
                "display_name": "Owner",
                "role": "owner",
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 403


def test_the_salt_falls_back_to_the_jwt_private_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOGIN_HASH_SALT", raising=False)
    monkeypatch.setenv("JWT_PRIVATE_KEY", "deployment-key-one")
    first = login_throttle.email_hash("owner@example.com")
    monkeypatch.setenv("JWT_PRIVATE_KEY", "deployment-key-two")
    second = login_throttle.email_hash("owner@example.com")

    assert first != second


def test_without_any_secret_the_salt_is_not_a_public_constant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LOGIN_HASH_SALT", raising=False)
    monkeypatch.delenv("JWT_PRIVATE_KEY", raising=False)
    digest = login_throttle.email_hash("owner@example.com")

    # The old source-code constant would produce this exact digest; a random
    # per-process key must not.
    import hashlib
    import hmac

    old = hmac.new(
        b"ledger-chat-login-attempts",
        f"email:{login_throttle.normalize_email('owner@example.com')}".encode(),
        hashlib.sha256,
    ).hexdigest()
    assert digest != old


def test_bootstrap_attempts_are_rate_limited_per_caller(
    client: TestClient, monkeypatch
) -> None:
    from src.routes import auth as auth_routes

    auth_routes._bootstrap_attempts.clear()
    monkeypatch.setattr(auth_routes, "_BOOTSTRAP_MAX_ATTEMPTS", 1)
    monkeypatch.delenv("SETUP_TOKEN", raising=False)
    app.dependency_overrides.clear()
    from src.config.database import get_db

    mock_db = AsyncMock()
    mock_db.scalar = AsyncMock(return_value=0)
    app.dependency_overrides[get_db] = lambda: mock_db
    body = {
        "email": "owner@example.com",
        "password": "Correct-Horse-Battery-9!",
        "display_name": "Owner",
        "role": "owner",
    }
    try:
        first = client.post("/api/v1/auth/register", json=body)
        second = client.post("/api/v1/auth/register", json=body)
    finally:
        app.dependency_overrides.clear()
        auth_routes._bootstrap_attempts.clear()

    assert first.status_code == 503
    assert second.status_code == 429
