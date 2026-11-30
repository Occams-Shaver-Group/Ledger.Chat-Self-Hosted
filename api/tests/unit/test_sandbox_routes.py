"""F1 — the sandbox redeem route.

Each test drives the real route through FastAPI's TestClient. The two things
that would need a database (the rate-limit count and the redemption write) are
replaced at the service seam; everything else — the mode gate, the service
secret, the HMAC, the expiry, the response shape — is the production code.

The HMAC tokens are minted here with ``sandbox_service.link_token``, which is
the same function the marketing site's algorithm is documented against, so a
tampered or expired link fails for the reason the test names.
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services import sandbox_service as svc

LINK_SECRET = "link-secret-for-tests"
REDEEM_SECRET = "redeem-secret-for-tests"
SIGNUP_ID = "3f6a1c62-0000-4000-8000-000000000001"
EMAIL = "visitor@example.com"


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(autouse=True)
def sandbox_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")
    monkeypatch.setenv("SANDBOX_LINK_SECRET", LINK_SECRET)
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", REDEEM_SECRET)
    monkeypatch.delenv("SANDBOX_USER_ROLE", raising=False)


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Replace the two DB-touching seams with recorders."""
    calls = {"rate": [], "failure": [], "redeem": []}

    async def _rate(db, ip_hash):
        calls["rate"].append(ip_hash)

    async def _failure(db, **kwargs):
        calls["failure"].append(kwargs)

    monkeypatch.setattr(svc, "check_rate_limit", _rate)
    monkeypatch.setattr(svc, "record_failure", _failure)
    return calls


def make_user(role: str = "accountant", email: str | None = None) -> User:
    now = datetime.now(timezone.utc)
    return User(
        id=uuid.uuid4(),
        email=email or "sandbox+0123456789abcdef@sandbox.invalid",
        hashed_password="$2b$12$not-returned",
        display_name="Sandbox guest 0123",
        role=role,
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def body(**overrides) -> dict:
    exp = int(time.time()) + 3600
    payload = {
        "e": EMAIL,
        "id": SIGNUP_ID,
        "exp": exp,
        "t": svc.link_token(EMAIL, SIGNUP_ID, exp, LINK_SECRET),
    }
    payload.update(overrides)
    return payload


def headers(secret: str | None = REDEEM_SECRET) -> dict:
    return {"X-Sandbox-Secret": secret} if secret is not None else {}


def patch_redeem(monkeypatch: pytest.MonkeyPatch, user: User | None = None) -> AsyncMock:
    user = user or make_user()
    fake = AsyncMock(
        return_value=svc.Redemption(
            user=user, access_token="signed-jwt", expires_in=28800
        )
    )
    monkeypatch.setattr(svc, "redeem", fake)
    return fake


# ---------------------------------------------------------------------------
# Presence and configuration
# ---------------------------------------------------------------------------


def test_the_endpoint_does_not_exist_without_sandbox_mode(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "0")

    resp = client.post(
        "/api/v1/sandbox/redeem", json=body(), headers=headers()
    )

    assert resp.status_code == 404


def test_the_route_is_404_before_body_validation_without_sandbox_mode(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even a malformed body must not reveal that the door exists."""
    monkeypatch.setenv("SANDBOX_MODE", "0")

    resp = client.post("/api/v1/sandbox/redeem", json={})

    assert resp.status_code == 404


def test_an_unset_redeem_secret_is_a_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SANDBOX_REDEEM_SECRET")

    resp = client.post(
        "/api/v1/sandbox/redeem", json=body(), headers=headers("anything")
    )

    assert resp.status_code == 503


@pytest.mark.parametrize("secret", ["wrong-secret", None])
def test_a_wrong_or_missing_service_secret_is_a_403(
    client: TestClient, secret: str | None
) -> None:
    resp = client.post(
        "/api/v1/sandbox/redeem", json=body(), headers=headers(secret)
    )

    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Success
# ---------------------------------------------------------------------------


def test_a_valid_link_is_exchanged_for_a_bearer_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    user = make_user()
    redeem = patch_redeem(monkeypatch, user)

    resp = client.post(
        "/api/v1/sandbox/redeem", json=body(), headers=headers()
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["access_token"] == "signed-jwt"
    assert payload["token_type"] == "bearer"
    assert payload["expires_in"] == 28800
    assert payload["user"]["role"] == "accountant"
    assert payload["user"]["email"] == user.email
    assert payload["user"]["is_active"] is True
    assert payload["user"]["created_at"]
    assert payload["user"]["updated_at"]
    assert "hashed_password" not in payload["user"]

    redeem.assert_awaited_once()


def test_the_link_redeemed_is_the_one_that_was_signed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The route hands the verified link — not the raw body — to redeem."""
    redeem = patch_redeem(monkeypatch)

    client.post("/api/v1/sandbox/redeem", json=body(), headers=headers())

    link = redeem.await_args.args[1]
    assert link.email == EMAIL
    assert link.email_hash == svc.email_hash(EMAIL)
    assert str(link.signup_id) == SIGNUP_ID


def test_the_endpoint_needs_no_user_session(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is included without _AUTH: a visitor has no session yet."""

    def _reject():
        from fastapi import HTTPException

        raise HTTPException(status_code=401, detail="no session here")

    app.dependency_overrides[get_current_user] = _reject
    patch_redeem(monkeypatch)

    resp = client.post(
        "/api/v1/sandbox/redeem", json=body(), headers=headers()
    )

    assert resp.status_code == 200


def test_the_client_address_is_hashed_not_stored(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    redeem = patch_redeem(monkeypatch)

    client.post(
        "/api/v1/sandbox/redeem",
        json=body(),
        headers={**headers(), "X-Forwarded-For": "203.0.113.7"},
    )

    ip_hash = redeem.await_args.kwargs["ip_hash"]
    assert ip_hash == svc.hash_ip("203.0.113.7", REDEEM_SECRET)
    assert "203.0.113.7" not in ip_hash


def test_the_user_agent_is_forwarded_for_the_audit_row(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    redeem = patch_redeem(monkeypatch)

    client.post(
        "/api/v1/sandbox/redeem",
        json=body(),
        headers={**headers(), "User-Agent": "pytest-agent"},
    )

    assert redeem.await_args.kwargs["user_agent"] == "pytest-agent"


# ---------------------------------------------------------------------------
# Rejections
# ---------------------------------------------------------------------------


def test_a_tampered_token_is_a_401_and_is_recorded(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, no_database: dict
) -> None:
    redeem = patch_redeem(monkeypatch)
    payload = body()
    payload["t"] = ("0" if payload["t"][0] != "0" else "1") + payload["t"][1:]

    resp = client.post("/api/v1/sandbox/redeem", json=payload, headers=headers())

    assert resp.status_code == 401
    redeem.assert_not_awaited()
    assert len(no_database["failure"]) == 1
    assert no_database["failure"][0]["email_hash"] == svc.email_hash(EMAIL)


def test_an_expired_link_is_a_401(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    redeem = patch_redeem(monkeypatch)
    exp = int(time.time()) - 3600

    resp = client.post(
        "/api/v1/sandbox/redeem",
        json=body(exp=exp, t=svc.link_token(EMAIL, SIGNUP_ID, exp, LINK_SECRET)),
        headers=headers(),
    )

    assert resp.status_code == 401
    redeem.assert_not_awaited()


def test_a_link_signed_with_another_secret_is_a_401(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    redeem = patch_redeem(monkeypatch)
    exp = int(time.time()) + 3600

    resp = client.post(
        "/api/v1/sandbox/redeem",
        json=body(exp=exp, t=svc.link_token(EMAIL, SIGNUP_ID, exp, "somewhere-else")),
        headers=headers(),
    )

    assert resp.status_code == 401
    redeem.assert_not_awaited()


def test_a_rejection_does_not_say_which_part_failed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_redeem(monkeypatch)
    tampered = client.post(
        "/api/v1/sandbox/redeem",
        json=body(t="0" * 32),
        headers=headers(),
    )
    expired_exp = int(time.time()) - 3600
    expired = client.post(
        "/api/v1/sandbox/redeem",
        json=body(
            exp=expired_exp,
            t=svc.link_token(EMAIL, SIGNUP_ID, expired_exp, LINK_SECRET),
        ),
        headers=headers(),
    )

    assert tampered.status_code == expired.status_code == 401
    assert tampered.json() == expired.json()


def test_a_missing_signup_id_is_a_422(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_redeem(monkeypatch)
    payload = body()
    payload.pop("id")

    resp = client.post("/api/v1/sandbox/redeem", json=payload, headers=headers())

    assert resp.status_code == 422


def test_a_malformed_email_is_a_422(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    patch_redeem(monkeypatch)

    resp = client.post(
        "/api/v1/sandbox/redeem",
        json=body(e="not-an-address"),
        headers=headers(),
    )

    assert resp.status_code == 422


def test_the_thirty_first_attempt_is_a_429(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    redeem = patch_redeem(monkeypatch)

    async def _limited(db, ip_hash):
        raise svc.SandboxRateLimitedError()

    monkeypatch.setattr(svc, "check_rate_limit", _limited)

    resp = client.post(
        "/api/v1/sandbox/redeem", json=body(), headers=headers()
    )

    assert resp.status_code == 429
    redeem.assert_not_awaited()


def test_the_rate_limit_is_checked_before_the_link_is_verified(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, no_database: dict
) -> None:
    patch_redeem(monkeypatch)

    async def _limited(db, ip_hash):
        raise svc.SandboxRateLimitedError()

    monkeypatch.setattr(svc, "check_rate_limit", _limited)

    client.post("/api/v1/sandbox/redeem", json=body(t="0" * 32), headers=headers())

    assert no_database["failure"] == []
