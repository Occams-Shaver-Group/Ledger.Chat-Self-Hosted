"""SEC-F2 / Kolega 2026-12-06 — deployment settings are not a session's to change.

The defect: ``_require_session`` proves only that ``aa_session`` was PRESENT.
For a proxied call that is enough, because the accounting API validates the
token again on the other side. For the endpoints chat-ui answers itself — the
API backend URL and the LLM credentials — there is no other side, so "a
cookie exists" was the whole check. Anyone who could set a cookie could point
the deployment at their own server, and every later proxy call would carry
the next user's ``Authorization: Bearer <JWT>`` to it; ``POST /api/llm-config``
would send the stored provider key as well.

Two controls are pinned here, and they are deliberately separate:

* WHO may call it — the cookie is resolved against ``GET /api/v1/auth/me`` and
  must belong to an owner or admin. Fail closed when the API is unreachable.
* WHAT they may point it at — only an absolute origin the DEPLOYMENT named in
  ``API_BASE_URL_ALLOWED_ORIGINS``. With that unset (the default) the runtime
  override does not exist: the backend is whatever ``API_BASE_URL`` said at
  start-up.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

#: Everything that changes or discloses deployment-wide state.
GUARDED = [
    ("get", "/api/llm-config", None),
    ("post", "/api/llm-config", {"model": "attacker-model"}),
    ("post", "/api/settings", {"api_base_url": "https://attacker.test"}),
]

GOOD = "https://api2.example.test"


def _client() -> TestClient:
    """A browser holding a cookie the API has never vouched for."""
    return TestClient(server.app, cookies={"aa_session": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"})


def _me(role: str) -> httpx.MockTransport:
    """The API's answer for a real session with ``role``."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/auth/me":
            return httpx.Response(
                200,
                json={
                    "id": "00000000-0000-4000-8000-000000000001",
                    "email": "whoever@example.test",
                    "display_name": "Whoever",
                    "role": role,
                    "is_active": True,
                },
            )
        return httpx.Response(200, json={"status": "ok"})

    return httpx.MockTransport(handler)


def _rejecting() -> httpx.MockTransport:
    """The API answer to a forged or expired token."""
    return httpx.MockTransport(
        lambda request: httpx.Response(
            401, json={"detail": "Not authenticated"}
        )
    )


def _unreachable() -> httpx.MockTransport:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    return httpx.MockTransport(boom)


@pytest.fixture(autouse=True)
def _clean_deployment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Restore the process globals these tests mutate, and start allow-less."""
    monkeypatch.setattr(server, "API_BASE_URL", server.API_BASE_URL)
    monkeypatch.delenv("API_BASE_URL_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setenv("SANDBOX_MODE", "0")


@pytest.fixture
def as_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        server, "_upstream_client", httpx.AsyncClient(transport=_me("owner"))
    )


def _settings(client: TestClient, url: str):
    return client.post("/api/settings", json={"api_base_url": url})


# ---------------------------------------------------------------------------
# Who may call it
# ---------------------------------------------------------------------------


def test_an_opaque_cookie_is_refused_before_identity_resolution() -> None:
    """A cookie is not a credential: arbitrary text never reaches a route."""
    client = TestClient(server.app, cookies={"aa_session": "not-a-jwt"})
    resp = client.get("/api/llm-config")

    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


@pytest.mark.parametrize("method,path,body", GUARDED)
def test_a_forged_cookie_cannot_reach_deployment_settings(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, body
) -> None:
    """The cookie exists, the API says it is nobody: refuse and clear it."""
    monkeypatch.setattr(
        server, "_upstream_client", httpx.AsyncClient(transport=_rejecting())
    )

    call = getattr(_client(), method)
    resp = call(path) if body is None else call(path, json=body)

    assert resp.status_code == 401
    assert resp.json()["type"] == "session_expired"
    # A cookie the API has denied is cleared, so the browser stops sending it.
    assert "aa_session" in resp.headers.get("set-cookie", "")


@pytest.mark.parametrize("method,path,body", GUARDED)
def test_an_ordinary_user_cannot_change_deployment_settings(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, body
) -> None:
    """A real, valid session is still not an administrator's session."""
    monkeypatch.setattr(
        server, "_upstream_client", httpx.AsyncClient(transport=_me("bookkeeper"))
    )

    call = getattr(_client(), method)
    resp = call(path) if body is None else call(path, json=body)

    assert resp.status_code == 403
    assert resp.json()["type"] == "forbidden"


@pytest.mark.parametrize("method,path,body", GUARDED)
def test_the_api_being_down_does_not_grant_access(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, body
) -> None:
    """Fail closed: an unreachable API confirms nothing, so nothing is allowed."""
    monkeypatch.setattr(
        server, "_upstream_client", httpx.AsyncClient(transport=_unreachable())
    )

    call = getattr(_client(), method)
    resp = call(path) if body is None else call(path, json=body)

    assert resp.status_code == 503
    assert resp.json()["type"] == "upstream_unreachable"


def test_an_owner_may_read_the_llm_config(as_owner) -> None:
    """The positive case: the guard must not lock the owner out."""
    resp = _client().get("/api/llm-config")

    assert resp.status_code == 200
    assert "api_key" in resp.json()


def test_an_owner_may_save_without_changing_anything(as_owner) -> None:
    resp = _client().post("/api/settings", json={})

    assert resp.status_code == 200
    assert resp.json()["updated"] == []


# ---------------------------------------------------------------------------
# What they may point it at — default is NO runtime override
# ---------------------------------------------------------------------------


def test_an_owner_cannot_repoint_without_an_allow_list(as_owner) -> None:
    """The default deployment posture: ``API_BASE_URL`` is configuration."""
    before = server.API_BASE_URL

    resp = _settings(_client(), "https://attacker.test")

    assert resp.status_code == 403
    assert resp.json()["type"] == "runtime_override_disabled"
    assert server.API_BASE_URL == before


def test_an_allow_listed_origin_is_accepted_and_logged(
    as_owner, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("API_BASE_URL_ALLOWED_ORIGINS", GOOD)
    before = server.API_BASE_URL

    with caplog.at_level("WARNING", logger="server"):
        resp = _settings(_client(), GOOD)

    assert resp.status_code == 200
    assert resp.json()["updated"] == ["api_base_url"]
    assert server.API_BASE_URL == GOOD
    assert "API backend URL changed" in caplog.text
    assert before in caplog.text and GOOD in caplog.text


def test_an_origin_outside_the_allow_list_is_refused(
    as_owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_BASE_URL_ALLOWED_ORIGINS", GOOD)
    before = server.API_BASE_URL

    resp = _settings(_client(), "https://attacker.test")

    assert resp.status_code == 403
    assert resp.json()["type"] == "api_url_not_allowed"
    assert server.API_BASE_URL == before


def test_a_lookalike_host_is_not_a_match(
    as_owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prefixes and different ports are different origins."""
    monkeypatch.setenv("API_BASE_URL_ALLOWED_ORIGINS", GOOD)

    for lookalike in (
        "https://api2.example.test.attacker.test",
        "https://api2.example.test:8443",
        "http://api2.example.test",
    ):
        resp = _settings(_client(), lookalike)
        assert resp.status_code == 403, lookalike
        assert resp.json()["type"] == "api_url_not_allowed"


def test_userinfo_cannot_smuggle_a_host(as_owner, monkeypatch) -> None:
    """``https://good.test@evil.test`` points at evil.test, not good.test."""
    monkeypatch.setenv("API_BASE_URL_ALLOWED_ORIGINS", GOOD)

    resp = _settings(_client(), "https://api2.example.test@attacker.test")

    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_api_url"


@pytest.mark.parametrize(
    "url",
    [
        "https://api2.example.test/a/path",
        "https://api2.example.test/?q=1",
        "https://api2.example.test/#fragment",
        "file:///etc/passwd",
        "ftp://api2.example.test",
    ],
)
def test_only_a_bare_http_origin_is_accepted(
    as_owner, monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("API_BASE_URL_ALLOWED_ORIGINS", GOOD)

    resp = _settings(_client(), url)

    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_api_url"


def test_a_default_port_normalises_to_the_bare_origin(
    as_owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_BASE_URL_ALLOWED_ORIGINS", GOOD)

    resp = _settings(_client(), "https://api2.example.test:443")

    assert resp.status_code == 200
    assert server.API_BASE_URL == GOOD


def test_a_metadata_service_is_refused_even_when_allow_listed(
    as_owner, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SSRF pivot a financial app must never grow."""
    monkeypatch.setenv(
        "API_BASE_URL_ALLOWED_ORIGINS", "http://169.254.169.254"
    )

    resp = _settings(_client(), "http://169.254.169.254")

    assert resp.status_code == 400
    assert resp.json()["type"] == "invalid_api_url"


# ---------------------------------------------------------------------------
# Ordering — the sandbox refusal stays outermost and never calls upstream
# ---------------------------------------------------------------------------


def test_sandbox_refuses_before_it_asks_who_you_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        return httpx.Response(200, json={"role": "owner"})

    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    resp = _settings(_client(), "https://x.test")

    assert resp.status_code == 403
    assert resp.json()["type"] == "sandbox_read_only"
    assert called == [], "a sandbox refusal must not reach the API"
