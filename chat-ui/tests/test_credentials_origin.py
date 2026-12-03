"""CONTRACT KEYS-5 — the Origin/Referer guard on credential proxy writes.

A browser attaches ``Origin`` (or ``Referer``) to a cross-site write even when
the session cookie rides along; the proxy refuses such a write locally, before
sandbox mode and before any upstream call.  Same-origin and explicitly
allowlisted origins pass, GETs are unaffected, and a request with neither
header is a non-browser client and forwards.

No live API and no network: the upstream seam is an ``httpx.MockTransport``.
``PLACEHOLDER_SECRET`` is an obvious dummy the proxy must never echo or log.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

PREFIX = "/api/v1/admin/credentials"
ENTITY_ID = "5b2f8f7e-0000-4000-8000-000000000002"
CREDENTIAL_ID = "9a1b2c3d-0000-4000-8000-000000000009"
PLACEHOLDER_SECRET = "placeholder-not-a-real-secret"

ORIGIN_REFUSED = {"status": "error", "type": "origin_refused"}
READ_ONLY = {"status": "error", "type": "sandbox_read_only"}


# ---------------------------------------------------------------------------
# Fixtures and the upstream seam
# ---------------------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    """A signed-in browser: the cookie the session middleware requires."""
    return TestClient(server.app, cookies={"aa_session": "test-token"})


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sandbox off, no allowlist, and no cached owner login between tests."""
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.delenv("CHATUI_ALLOWED_ORIGINS", raising=False)
    monkeypatch.setattr(server, "_admin_token", None)
    monkeypatch.setattr(server, "_admin_login_tried", False)


def _mock(
    monkeypatch: pytest.MonkeyPatch,
    status: int = 200,
    payload: dict | None = None,
) -> list[httpx.Request]:
    """Point both upstream seams at a recording MockTransport."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        if payload is None:
            return httpx.Response(
                status,
                json={
                    "ok": True,
                    "method": request.method,
                    "path": request.url.path,
                },
            )
        return httpx.Response(status, json=payload)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", http)
    monkeypatch.setattr(server, "_llm_upstream_client", http)
    return captured


def _user_create_body() -> dict:
    return {
        "provider_id": "llm.deepseek",
        "name": "default",
        "fields": {"api_key": PLACEHOLDER_SECRET},
    }


# ---------------------------------------------------------------------------
# 1. A cross-origin write is refused before the upstream
# ---------------------------------------------------------------------------


def test_a_cross_origin_user_create_is_refused_without_upstream(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "https://evil.test"},
    )

    assert response.status_code == 403
    assert response.json() == ORIGIN_REFUSED
    assert captured == []


# ---------------------------------------------------------------------------
# 2. The request's own origin passes
# ---------------------------------------------------------------------------


def test_the_request_own_origin_is_allowed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID, "status": "active"})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 201
    assert len(captured) == 1
    assert captured[0].url.path == PREFIX + "/user"


def test_a_referer_from_the_request_own_origin_is_allowed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Referer": "http://testserver/some/page?x=1"},
    )

    assert response.status_code == 201
    assert len(captured) == 1


def test_a_cross_origin_referer_is_refused_when_origin_is_absent(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Referer": "https://evil.test/keys"},
    )

    assert response.status_code == 403
    assert response.json() == ORIGIN_REFUSED
    assert captured == []


# ---------------------------------------------------------------------------
# 3. An explicit allowlist entry passes
# ---------------------------------------------------------------------------


def test_an_allowlisted_origin_is_allowed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CHATUI_ALLOWED_ORIGINS", "https://app.example.test")
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "https://app.example.test"},
    )

    assert response.status_code == 201
    assert len(captured) == 1


def test_the_allowlist_is_trimmed_and_tolerates_a_trailing_slash(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "CHATUI_ALLOWED_ORIGINS",
        " https://one.example.test , https://app.example.test/ ",
    )
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "https://app.example.test"},
    )

    assert response.status_code == 201
    assert len(captured) == 1


def test_an_origin_with_a_path_is_compared_by_scheme_and_host(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only ``scheme://netloc`` is an origin; a path is not part of it."""
    monkeypatch.setenv("CHATUI_ALLOWED_ORIGINS", "https://app.example.test")
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "https://app.example.test/some/path"},
    )

    assert response.status_code == 201
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# 4. No Origin/Referer is a non-browser client and forwards
# ---------------------------------------------------------------------------


def test_a_request_with_no_origin_or_referer_forwards(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user", json=_user_create_body()
    )

    assert response.status_code == 201
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# 5. GET is not origin-checked
# ---------------------------------------------------------------------------


def test_a_get_with_an_evil_origin_still_forwards(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 200, {"providers": []})

    response = client.get(
        "/api/admin/credentials/providers",
        headers={"Origin": "https://evil.test"},
    )

    assert response.status_code == 200
    assert response.json() == {"providers": []}
    assert len(captured) == 1
    assert captured[0].method == "GET"


def test_an_entity_get_with_an_evil_origin_still_forwards(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured = _mock(monkeypatch, 200, {"credentials": [], "total": 0})

    response = client.get(
        "/api/admin/credentials/entity",
        params={"entity_id": ENTITY_ID},
        headers={"Origin": "https://evil.test"},
    )

    assert response.status_code == 200
    assert len(captured) == 1


# ---------------------------------------------------------------------------
# 6. ``Origin: null`` and malformed values are refused
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "origin",
    [
        "null",
        "Null",
        "",
        "not-a-url",
        "//evil.test",
        "https://",
        "http:///path-only",
        "evil.test",
    ],
)
def test_a_null_or_malformed_origin_is_refused(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": origin},
    )

    assert response.status_code == 403, origin
    assert response.json() == ORIGIN_REFUSED
    assert captured == []


# ---------------------------------------------------------------------------
# 7. Origin passes, then sandbox refuses: the guard order is origin first
# ---------------------------------------------------------------------------


def test_the_origin_guard_then_the_sandbox_guard(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "http://testserver"},
    )

    assert response.status_code == 403
    assert response.json() == READ_ONLY
    assert captured == []


def test_in_sandbox_a_cross_origin_write_is_still_origin_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Origin check runs before the sandbox check, so this is not 403
    ``sandbox_read_only``."""
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID})

    response = client.post(
        "/api/admin/credentials/user",
        json=_user_create_body(),
        headers={"Origin": "https://evil.test"},
    )

    assert response.status_code == 403
    assert response.json() == ORIGIN_REFUSED
    assert captured == []


# ---------------------------------------------------------------------------
# 8. Every write route is guarded
# ---------------------------------------------------------------------------

_ENTITY_QUERY = "?entity_id=" + ENTITY_ID

EVIL_WRITES = [
    (
        "post",
        "/api/admin/credentials/user",
        _user_create_body(),
    ),
    (
        "put",
        f"/api/admin/credentials/user/{CREDENTIAL_ID}",
        {"fields": {"api_key": PLACEHOLDER_SECRET}},
    ),
    ("delete", f"/api/admin/credentials/user/{CREDENTIAL_ID}", None),
    (
        "post",
        "/api/admin/credentials/entity" + _ENTITY_QUERY,
        {
            "provider_id": "payments.stripe",
            "name": "default",
            "fields": {"secret_key": PLACEHOLDER_SECRET},
        },
    ),
    (
        "put",
        f"/api/admin/credentials/entity/{CREDENTIAL_ID}" + _ENTITY_QUERY,
        {"fields": {"secret_key": PLACEHOLDER_SECRET}},
    ),
    ("delete", f"/api/admin/credentials/entity/{CREDENTIAL_ID}" + _ENTITY_QUERY, None),
]


@pytest.mark.parametrize("method,path,body", EVIL_WRITES)
def test_every_write_route_refuses_a_cross_origin(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict | None,
) -> None:
    captured = _mock(monkeypatch, 200, {"ok": True})
    kwargs = {"json": body} if body is not None else {}

    response = getattr(client, method)(
        path, headers={"Origin": "https://evil.test"}, **kwargs
    )

    assert response.status_code == 403
    assert response.json() == ORIGIN_REFUSED
    assert captured == []


@pytest.mark.parametrize(
    "method,path,body",
    [(method, path, body) for method, path, body in EVIL_WRITES],
)
def test_every_write_route_forwards_a_same_origin_write(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict | None,
) -> None:
    captured = _mock(monkeypatch, 200, {"ok": True})
    kwargs = {"json": body} if body is not None else {}

    response = getattr(client, method)(
        path, headers={"Origin": "http://testserver"}, **kwargs
    )

    assert response.status_code == 200
    assert len(captured) == 1
    # The body is forwarded and the proxy never echoes a secret.
    if body is not None:
        assert json.loads(captured[0].content) == body
        assert PLACEHOLDER_SECRET not in response.text
