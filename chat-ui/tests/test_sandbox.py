# /Users/johnpellew/agentic-accounting-v3/chat-ui/tests/test_sandbox.py

"""Contract F1 — the sandbox entry flow in chat-ui.

Two doors matter here and they must never trade places:

* ``/sandbox`` + ``/sandbox/redeem`` are how a visitor with a signed link gets
  an ``aa_session`` cookie, and
* ``/api/login`` is how a self-hosted owner gets one — and it is closed the
  moment ``SANDBOX_MODE=1``.

The link token never reaches this process in a URL. The landing page reads the
fragment in JavaScript; these tests assert the server-rendered HTML never
echoes whatever a caller puts in the query string.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

REDEEM_PATH = "/api/v1/sandbox/redeem"
LINK = {
    "e": "visitor@example.com",
    "id": "3f6a1c62-0000-4000-8000-000000000001",
    "exp": 1790000000,
    "t": "0123456789abcdef0123456789abcdef",
}


@pytest.fixture
def sandbox_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")
    monkeypatch.setenv("SANDBOX_REDEEM_SECRET", "redeem-secret")
    monkeypatch.delenv("COOKIE_SECURE", raising=False)


@pytest.fixture
def sandbox_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.delenv("SANDBOX_REDEEM_SECRET", raising=False)


@pytest.fixture
def client() -> TestClient:
    return TestClient(server.app, follow_redirects=False)


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Point the upstream seam at a MockTransport the test can steer."""
    state: dict = {
        "status": 200,
        "json": {"access_token": "jwt-from-api", "expires_in": 28800},
        "requests": [],
        "raise": None,
    }

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        if state["raise"] is not None:
            raise state["raise"]
        return httpx.Response(state["status"], json=state["json"])

    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return state


# ---------------------------------------------------------------------------
# GET /sandbox — the landing page
# ---------------------------------------------------------------------------


def test_the_landing_page_is_public_and_offers_the_button(
    client: TestClient, sandbox_on: None
) -> None:
    resp = client.get("/sandbox")

    assert resp.status_code == 200
    assert "Enter the sandbox" in resp.text
    assert "This is a private sandbox — use the link in your email" in resp.text
    assert "https://ledger-chat.com/#sandbox" in resp.text


def test_the_landing_page_is_not_cached(client: TestClient, sandbox_on: None) -> None:
    resp = client.get("/sandbox")

    assert resp.headers["cache-control"] == "no-store"


def test_the_landing_page_never_renders_a_token_from_the_query_string(
    client: TestClient, sandbox_on: None
) -> None:
    resp = client.get(
        "/sandbox", params={"e": "leak@example.com", "t": "supersecrettoken"}
    )

    assert resp.status_code == 200
    assert "leak@example.com" not in resp.text
    assert "supersecret token" not in resp.text
    assert "supersecrettoken" not in resp.text


def test_a_get_consumes_nothing_and_calls_no_one(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    client.get("/sandbox", params=LINK)

    assert upstream["requests"] == []


def test_the_page_asks_for_no_referrer(client: TestClient, sandbox_on: None) -> None:
    resp = client.get("/sandbox")

    assert 'name="referrer" content="no-referrer"' in resp.text


# ---------------------------------------------------------------------------
# POST /sandbox/redeem — success
# ---------------------------------------------------------------------------


def test_a_valid_link_sets_the_session_cookie_and_redirects_home(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    resp = client.post("/sandbox/redeem", json=LINK)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    assert resp.cookies.get("aa_session") == "jwt-from-api"
    assert "jwt-from-api" not in resp.text


def test_the_cookie_carries_every_sandbox_flag(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    resp = client.post("/sandbox/redeem", json=LINK)

    header = resp.headers["set-cookie"].lower()
    assert "aa_session=jwt-from-api" in header
    assert "httponly" in header
    assert "secure" in header
    assert "samesite=strict" in header
    assert "path=/" in header
    assert "max-age=28800" in header


def test_the_secure_flag_follows_cookie_secure(
    client: TestClient, sandbox_on: None, upstream: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COOKIE_SECURE", "0")

    resp = client.post("/sandbox/redeem", json=LINK)

    header = resp.headers["set-cookie"].lower()
    assert "secure" not in header
    assert "httponly" in header


def test_the_api_is_called_with_the_service_secret_and_the_four_fields(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    client.post("/sandbox/redeem", json=LINK)

    assert len(upstream["requests"]) == 1
    request = upstream["requests"][0]
    assert request.method == "POST"
    assert request.url.path == REDEEM_PATH
    assert request.headers["x-sandbox-secret"] == "redeem-secret"
    assert request.headers.get("authorization") is None
    import json

    assert json.loads(request.content) == LINK


def test_the_visitors_address_is_forwarded_for_the_api_rate_limit(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    """The API sees chat-ui, not the browser; the first XFF hop must survive."""
    client.post(
        "/sandbox/redeem",
        json=LINK,
        headers={"X-Forwarded-For": "203.0.113.9, 10.0.0.1"},
    )

    request = upstream["requests"][0]
    assert request.headers["x-forwarded-for"] == "203.0.113.9"


def test_the_ttl_the_api_reports_becomes_the_cookie_max_age(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    upstream["json"] = {"access_token": "short", "expires_in": 900}

    resp = client.post("/sandbox/redeem", json=LINK)

    assert "max-age=900" in resp.headers["set-cookie"].lower()


# ---------------------------------------------------------------------------
# POST /sandbox/redeem — failures are one generic page
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 404, 422, 429])
def test_a_rejected_link_renders_the_generic_page(
    client: TestClient, sandbox_on: None, upstream: dict, status: int
) -> None:
    upstream["status"] = status
    upstream["json"] = {"detail": "Invalid or expired sandbox link"}

    resp = client.post("/sandbox/redeem", json=LINK)

    assert resp.status_code == 401
    assert "This link is not valid" in resp.text
    assert "aa_session" not in resp.cookies
    assert LINK["e"] not in resp.text
    assert LINK["t"] not in resp.text


def test_an_unreachable_api_is_a_generic_failure(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    upstream["raise"] = httpx.ConnectError("no route to the api")

    resp = client.post("/sandbox/redeem", json=LINK)

    assert resp.status_code == 502
    assert "This link is not valid" in resp.text
    assert "aa_session" not in resp.cookies


def test_a_200_without_a_token_is_a_generic_failure(
    client: TestClient, sandbox_on: None, upstream: dict
) -> None:
    upstream["json"] = {"token_type": "bearer"}

    resp = client.post("/sandbox/redeem", json=LINK)

    assert resp.status_code == 502
    assert "aa_session" not in resp.cookies


def test_sandbox_mode_off_means_the_redeem_door_is_shut(
    client: TestClient, sandbox_off: None, upstream: dict
) -> None:
    resp = client.post("/sandbox/redeem", json=LINK)

    assert resp.status_code == 401
    assert "This link is not valid" in resp.text
    assert upstream["requests"] == []


def test_a_missing_redeem_secret_is_not_configured(
    client: TestClient, sandbox_on: None, upstream: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SANDBOX_REDEEM_SECRET")

    resp = client.post("/sandbox/redeem", json=LINK)

    assert resp.status_code == 503
    assert upstream["requests"] == []


# ---------------------------------------------------------------------------
# The password door is closed in the sandbox
# ---------------------------------------------------------------------------


def test_post_login_is_closed_in_sandbox_mode(
    client: TestClient, sandbox_on: None
) -> None:
    resp = client.post(
        "/api/login", json={"email": "owner@example.com", "password": "pw"}
    )

    assert resp.status_code == 404
    assert resp.json() == {"status": "error", "type": "sandbox_link_required"}
    assert "aa_session" not in resp.cookies


def test_post_signup_is_closed_in_sandbox_mode(
    client: TestClient, sandbox_on: None
) -> None:
    resp = client.post(
        "/api/signup",
        json={
            "display_name": "Visitor",
            "email": "visitor@example.com",
            "password": "Correct-Horse-Battery-9!",
        },
    )

    assert resp.status_code == 404
    assert resp.json() == {"status": "error", "type": "sandbox_link_required"}
    assert "aa_session" not in resp.cookies


def test_get_login_is_closed_in_sandbox_mode(
    client: TestClient, sandbox_on: None
) -> None:
    resp = client.get("/api/login")

    assert resp.status_code == 404
    assert resp.json() == {"status": "error", "type": "sandbox_link_required"}


def test_get_login_keeps_answering_405_when_the_sandbox_is_off(
    client: TestClient, sandbox_off: None
) -> None:
    resp = client.get("/api/login")

    assert resp.status_code == 405


def test_post_login_still_works_when_the_sandbox_is_off(
    client: TestClient, sandbox_off: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal self-hosted behaviour is untouched."""

    class _FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, **kwargs):
            return httpx.Response(
                200,
                json={"access_token": "owner-token", "user": {"email": json["email"]}},
            )

    monkeypatch.setattr(server.httpx, "AsyncClient", _FakeClient)

    resp = client.post(
        "/api/login", json={"email": "owner@example.com", "password": "pw"}
    )

    assert resp.status_code == 200
    assert resp.cookies.get("aa_session") == "owner-token"


# ---------------------------------------------------------------------------
# The served page knows which mode it is in
# ---------------------------------------------------------------------------


def test_the_page_reports_sandbox_mode(
    client: TestClient, sandbox_on: None
) -> None:
    body = client.get("/").text

    assert 'window.__AA_SANDBOX__ = "true" === "true";' in body
    assert 'window.__AA_SITE_URL__ = "https://ledger-chat.com";' in body
    assert "__AA_SANDBOX_VALUE__" not in body
    assert "__AA_SITE_URL_VALUE__" not in body


def test_the_page_reports_normal_mode(
    client: TestClient, sandbox_off: None
) -> None:
    body = client.get("/").text

    assert 'window.__AA_SANDBOX__ = "false" === "true";' in body
    assert "__AA_SANDBOX_VALUE__" not in body


def test_the_site_url_is_configurable(
    client: TestClient, sandbox_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_SITE_URL", "https://example.test")

    body = client.get("/").text

    assert 'window.__AA_SITE_URL__ = "https://example.test";' in body
