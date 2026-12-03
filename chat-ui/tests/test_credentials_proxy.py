"""CONTRACT KEYS-4 — the chat-ui credential proxy.

Nine explicit routes over the F2 admin API.  A session is required (the
``/api/`` middleware refuses a request without one), the caller's own bearer
is forwarded, entity routes carry the caller's query string, writes are
refused locally in sandbox mode, and a transport failure is a 502.

No live API and no network: the upstream seam is an ``httpx.MockTransport``.
Every value named ``PLACEHOLDER_SECRET`` is an obvious dummy — no test asserts
or prints a real secret, and the body must never reach the log.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"

PREFIX = "/api/v1/admin/credentials"
ENTITY_ID = "5b2f8f7e-0000-4000-8000-000000000002"
CREDENTIAL_ID = "9a1b2c3d-0000-4000-8000-000000000009"

#: An obvious dummy. It is never a real key and is never echoed by the proxy.
PLACEHOLDER_SECRET = "placeholder-not-a-real-secret"

READ_ONLY = {"status": "error", "type": "sandbox_read_only"}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    """A signed-in browser: the cookie the middleware requires."""
    return TestClient(server.app, cookies={"aa_session": "test-token"})


@pytest.fixture
def sandbox_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")


@pytest.fixture
def sandbox_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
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
                    "query": dict(request.url.params),
                },
            )
        return httpx.Response(status, json=payload)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", http)
    monkeypatch.setattr(server, "_llm_upstream_client", http)
    return captured


def _mock_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused by the test transport")

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", http)
    monkeypatch.setattr(server, "_llm_upstream_client", http)


# ---------------------------------------------------------------------------
# 1. The session gate
# ---------------------------------------------------------------------------


def test_providers_requires_a_session() -> None:
    """No cookie -> 401 before any upstream call (the existing middleware)."""
    anonymous = TestClient(server.app)

    resp = anonymous.get("/api/admin/credentials/providers")

    assert resp.status_code == 401
    assert resp.json()["type"] == "unauthenticated"


# ---------------------------------------------------------------------------
# 2. Providers — path, bearer and status/JSON passthrough
# ---------------------------------------------------------------------------


def test_providers_forwards_to_the_credential_prefix(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock(monkeypatch, 200, {"providers": []})

    resp = client.get("/api/admin/credentials/providers")

    assert resp.status_code == 200
    assert resp.json() == {"providers": []}
    assert len(captured) == 1
    request = captured[0]
    assert request.method == "GET"
    assert request.url.path == PREFIX + "/providers"
    assert request.headers["authorization"] == "Bearer test-token"
    assert request.content == b""


def test_an_upstream_status_and_json_pass_through_unchanged(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    detail = {
        "detail": {
            "type": "vault_unavailable",
            "message": "the credential vault is not configured",
            "field": None,
        }
    }
    _mock(monkeypatch, 503, detail)

    resp = client.get("/api/admin/credentials/user")

    assert resp.status_code == 503
    assert resp.json() == detail


# ---------------------------------------------------------------------------
# 3. Create — the body is forwarded, the status is 201, the body is not logged
# ---------------------------------------------------------------------------


def test_create_user_credential_forwards_the_body_and_201(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = {
        "provider_id": "llm.deepseek",
        "name": "default",
        "fields": {"api_key": PLACEHOLDER_SECRET},
    }
    created = {
        "id": CREDENTIAL_ID,
        "provider_id": "llm.deepseek",
        "category": "llm",
        "scope_type": "user",
        "name": "default",
        "fingerprint": "abcdef0123456789",
        "field_names": ["api_key"],
        "status": "active",
    }
    captured = _mock(monkeypatch, 201, created)
    caplog.clear()
    caplog.set_level("DEBUG")

    resp = client.post("/api/admin/credentials/user", json=body)

    assert resp.status_code == 201
    assert resp.json() == created
    assert len(captured) == 1
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == PREFIX + "/user"
    assert request.headers["authorization"] == "Bearer test-token"
    assert json.loads(request.content) == body
    # The proxy must not put a credential body into the log.
    assert PLACEHOLDER_SECRET not in caplog.text


# ---------------------------------------------------------------------------
# 4. Rotate and revoke — user paths
# ---------------------------------------------------------------------------


def test_rotate_user_credential_forwards_path_and_body(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"name": "default", "fields": {"api_key": PLACEHOLDER_SECRET}}
    captured = _mock(monkeypatch, 200, {"id": CREDENTIAL_ID, "status": "active"})

    resp = client.put(f"/api/admin/credentials/user/{CREDENTIAL_ID}", json=body)

    assert resp.status_code == 200
    assert resp.json() == {"id": CREDENTIAL_ID, "status": "active"}
    request = captured[0]
    assert request.method == "PUT"
    assert request.url.path == PREFIX + f"/user/{CREDENTIAL_ID}"
    assert json.loads(request.content) == body


def test_revoke_user_credential_forwards_the_delete(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock(monkeypatch, 200, {"id": CREDENTIAL_ID, "status": "revoked"})

    resp = client.delete(f"/api/admin/credentials/user/{CREDENTIAL_ID}")

    assert resp.status_code == 200
    assert resp.json()["status"] == "revoked"
    request = captured[0]
    assert request.method == "DELETE"
    assert request.url.path == PREFIX + f"/user/{CREDENTIAL_ID}"
    assert request.content == b""


# ---------------------------------------------------------------------------
# 5. Entity routes — the caller's query string travels with every call
# ---------------------------------------------------------------------------


def test_entity_list_forwards_the_entity_query(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock(monkeypatch, 200, {"credentials": [], "total": 0})

    resp = client.get(
        "/api/admin/credentials/entity", params={"entity_id": ENTITY_ID}
    )

    assert resp.status_code == 200
    assert resp.json() == {"credentials": [], "total": 0}
    request = captured[0]
    assert request.method == "GET"
    assert request.url.path == PREFIX + "/entity"
    assert request.url.params["entity_id"] == ENTITY_ID


def test_entity_create_forwards_the_query_and_body(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {
        "provider_id": "payments.stripe",
        "name": "default",
        "fields": {"secret_key": PLACEHOLDER_SECRET},
    }
    captured = _mock(monkeypatch, 201, {"id": CREDENTIAL_ID, "status": "active"})

    resp = client.post(
        "/api/admin/credentials/entity",
        params={"entity_id": ENTITY_ID},
        json=body,
    )

    assert resp.status_code == 201
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == PREFIX + "/entity"
    assert request.url.params["entity_id"] == ENTITY_ID
    assert json.loads(request.content) == body


def test_entity_rotate_forwards_the_query_and_body(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = {"name": "eu-store", "fields": {"api_key": PLACEHOLDER_SECRET}}
    captured = _mock(monkeypatch, 200, {"id": CREDENTIAL_ID, "status": "active"})

    resp = client.put(
        f"/api/admin/credentials/entity/{CREDENTIAL_ID}",
        params={"entity_id": ENTITY_ID},
        json=body,
    )

    assert resp.status_code == 200
    request = captured[0]
    assert request.method == "PUT"
    assert request.url.path == PREFIX + f"/entity/{CREDENTIAL_ID}"
    assert request.url.params["entity_id"] == ENTITY_ID
    assert json.loads(request.content) == body


def test_entity_revoke_forwards_the_query(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock(monkeypatch, 200, {"id": CREDENTIAL_ID, "status": "revoked"})

    resp = client.delete(
        f"/api/admin/credentials/entity/{CREDENTIAL_ID}",
        params={"entity_id": ENTITY_ID},
    )

    assert resp.status_code == 200
    request = captured[0]
    assert request.method == "DELETE"
    assert request.url.path == PREFIX + f"/entity/{CREDENTIAL_ID}"
    assert request.url.params["entity_id"] == ENTITY_ID
    assert request.content == b""


# ---------------------------------------------------------------------------
# 6. Sandbox — every non-GET is refused locally; GET still forwards
# ---------------------------------------------------------------------------

_ENTITY_QUERY = "?entity_id=" + ENTITY_ID

SANDBOX_WRITES = [
    (
        "post",
        "/api/admin/credentials/user",
        {
            "provider_id": "llm.deepseek",
            "name": "default",
            "fields": {"api_key": PLACEHOLDER_SECRET},
        },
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


@pytest.mark.parametrize("method,path,body", SANDBOX_WRITES)
def test_sandbox_refuses_every_write_without_upstream(
    client: TestClient,
    sandbox_on: None,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    body: dict | None,
) -> None:
    captured = _mock(monkeypatch, 200, {"ok": True})
    kwargs = {"json": body} if body is not None else {}

    resp = getattr(client, method)(path, **kwargs)

    assert resp.status_code == 403
    assert resp.json() == READ_ONLY
    # Refused before it could reach the API: no request was made.
    assert captured == []


def test_sandbox_still_forwards_a_get(
    client: TestClient,
    sandbox_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _mock(monkeypatch, 200, {"credentials": [], "total": 0})

    resp = client.get(
        "/api/admin/credentials/entity", params={"entity_id": ENTITY_ID}
    )

    assert resp.status_code == 200
    assert len(captured) == 1
    assert captured[0].url.path == PREFIX + "/entity"
    # In the sandbox the visitor's own token is the only identity forwarded.
    assert captured[0].headers["authorization"] == "Bearer test-token"


# ---------------------------------------------------------------------------
# 7. Transport failure -> 502 upstream_unreachable
# ---------------------------------------------------------------------------


def test_a_transport_failure_is_502(
    client: TestClient,
    sandbox_off: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_failure(monkeypatch)

    resp = client.get("/api/admin/credentials/providers")

    assert resp.status_code == 502
    body = resp.json()
    assert body["status"] == "error"
    assert body["type"] == "upstream_unreachable"


# ---------------------------------------------------------------------------
# 8. Static UI checks — entry points, tabs, sandbox hiding, no key literal
# ---------------------------------------------------------------------------


def _credential_js_block(html: str) -> str:
    """The new credentials section only, not the rest of the page."""
    return html.split("//  API KEYS (CONTRACT KEYS-4)", 1)[1].split(
        "//  ADMIN (F27)", 1
    )[0]


def test_the_page_has_the_credentials_entry_points() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    for marker in (
        'id="credentials-btn"',
        'id="credentials-overlay"',
        'id="credentials-company-tab"',
        'data-credential-scope="user"',
        'data-credential-scope="entity"',
        "window.openCredentials",
        "window.saveCredential",
        'id="credential-form"',
        'id="credentials-list"',
        'id="credentials-status"',
        'id="credentials-error"',
    ):
        assert marker in html, marker

    # The write-once promise is stated in the modal.
    assert "Secrets are write-only. They are never shown again." in html


def test_the_credentials_button_is_hidden_in_sandbox_mode() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    apply = html.split("function applySandboxUi() {", 1)[1].split("\n}", 1)[0]
    hide_list = apply.split("].forEach", 1)[0]

    assert "'credentials-btn'" in hide_list
    assert "el.style.display = 'none'" in apply


def test_no_key_shaped_literal_is_added_by_the_panel() -> None:
    """The new UI carries no provider-key literal (values travel in inputs)."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    block = _credential_js_block(html)

    assert "sk-" not in block
    assert not re.search(r"\bsk-[A-Za-z0-9]{8,}", block)


def test_the_credentials_ui_never_stores_a_secret_in_the_browser() -> None:
    """No localStorage/sessionStorage/AppState write in the new section."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    block = _credential_js_block(html)

    assert "localStorage.setItem" not in block
    assert "sessionStorage.setItem" not in block
    assert "AppState.entityId =" not in block
    assert "location.hash" not in block
    assert "location.search" not in block
    # State holds metadata (ids, provider specs) only; the secret lives in the
    # input until the request leaves and is then cleared.
    assert "clearCredentialSecretInputs();" in block
