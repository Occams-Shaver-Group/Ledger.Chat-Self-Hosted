"""Contract F2 — the chat-ui half of the sandbox guard.

Three boundaries are asserted here and they are deliberately separate:

* the five admin writes are refused **locally** in sandbox mode (403
  ``sandbox_read_only``) and never forwarded upstream;
* with no session, ``_admin_auth_headers`` returns nothing in sandbox mode —
  the owner service account is never substituted for a visitor;
* ``POST /api/sandbox/event`` exists only in sandbox mode, logs one structured
  line, and the served page carries the banner / share / expired hooks with
  the admin controls hidden and the bug button untouched.

Normal-mode tests sit alongside each group: the same five routes forward as
before, the owner fallback still works, the event route is a 404 and the login
overlay behaviour is unchanged.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
import pytest
from fastapi.testclient import TestClient

import server

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"


@pytest.fixture
def admin_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admit the caller past the SEC-F2 deployment-settings guard.

    These tests are about what the settings endpoints DO, not who may call
    them; the guard itself is asserted in tests/test_admin_settings_guard.py
    against a real identity lookup.
    """

    async def _admit() -> None:
        return None

    monkeypatch.setattr(server, "_require_admin", _admit)


ENTITY_ID = "5b2f8f7e-0000-4000-8000-000000000002"
READ_ONLY = {"status": "error", "type": "sandbox_read_only"}

#: (method, path, body) — every admin write the contract names.
ADMIN_WRITES = [
    ("post", "/api/settings", {"api_base_url": "https://evil.test"}),
    ("post", "/api/llm-config", {"model": "attacker-model"}),
    ("post", "/api/entities", {"name": "Visitor Ltd"}),
    ("patch", f"/api/entities/{ENTITY_ID}", {"name": "Renamed"}),
    ("delete", f"/api/entities/{ENTITY_ID}", None),
]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def sandbox_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_MODE", "1")


@pytest.fixture
def sandbox_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOX_MODE", raising=False)
    monkeypatch.setattr(server, "_admin_token", None)
    monkeypatch.setattr(server, "_admin_login_tried", False)


@pytest.fixture
def client() -> TestClient:
    """A visitor's browser: the session cookie the middleware requires."""
    return TestClient(server.app, cookies={"aa_session": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"})


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Request]:
    """Record what reaches the accounting API; never a real socket."""
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", http)
    monkeypatch.setattr(server, "_llm_upstream_client", http)
    return captured


# ---------------------------------------------------------------------------
# The five admin writes — blocked in sandbox mode, forwarded otherwise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("method,path,body", ADMIN_WRITES)
def test_the_admin_writes_are_refused_locally(
    client: TestClient,
    sandbox_on: None,
    upstream: list[httpx.Request],
    method: str,
    path: str,
    body: dict | None,
) -> None:
    kwargs = {"json": body} if body is not None else {}
    resp = getattr(client, method)(path, **kwargs)

    assert resp.status_code == 403
    assert resp.json() == READ_ONLY
    # Refused here, not forwarded: the API never sees the attempt.
    assert upstream == []


def test_the_llm_config_read_is_not_a_visitors_view(
    client: TestClient, sandbox_on: None, upstream: list[httpx.Request]
) -> None:
    """SEC-F2: the deployment's provider/model is an administrator's view.

    It is refused locally, before the guard could ask the API who the visitor
    is — a sandbox user's role cannot make a deployment-wide read legitimate.
    """
    resp = client.get("/api/llm-config")

    assert resp.status_code == 403
    assert resp.json() == READ_ONLY
    assert upstream == []


def test_the_admin_writes_forward_outside_sandbox_mode(
    client: TestClient,
    sandbox_off: None,
    upstream: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
    admin_ok: None,
) -> None:
    """Normal mode: the same five routes reach the accounting API as today."""
    # Empty bodies keep these two handlers from rewriting global config; the
    # assertion is the forward, not the payload.
    monkeypatch.setattr(
        server, "LLM_CONFIG", {"api_url": "", "model": "", "api_key": ""}
    )

    assert client.post("/api/settings", json={}).status_code == 200
    assert client.post("/api/llm-config", json={}).status_code == 200
    assert client.post("/api/entities", json={"name": "Acme"}).status_code == 200
    assert (
        client.patch(
            f"/api/entities/{ENTITY_ID}", json={"name": "Renamed"}
        ).status_code
        == 200
    )
    assert client.delete(f"/api/entities/{ENTITY_ID}").status_code == 200

    # The three entity writes are the ones that must reach the API.
    assert [r.method for r in upstream] == ["POST", "PATCH", "DELETE"]


# ---------------------------------------------------------------------------
# _admin_auth_headers — no owner fallback in sandbox mode
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_no_session_means_no_identity_in_sandbox_mode(
    sandbox_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner service account must never stand in for a visitor."""
    called: list[bool] = []

    async def _owner_login() -> str:
        called.append(True)
        return "owner-token"

    monkeypatch.setattr(server, "_admin_login", _owner_login)

    assert await server._admin_auth_headers() == {}
    assert called == []


@pytest.mark.anyio
async def test_the_owner_fallback_is_never_used_by_http_routes(
    sandbox_off: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def _owner_login() -> str:
        calls.append("called")
        return "owner-token"

    monkeypatch.setattr(server, "_admin_login", _owner_login)

    assert await server._admin_auth_headers() == {}
    assert calls == []


@pytest.mark.anyio
async def test_a_session_always_wins(
    sandbox_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even in the sandbox, the visitor's own token is forwarded as-is."""
    async def _owner_login() -> str:  # pragma: no cover - must not run
        raise AssertionError("owner login attempted in the sandbox")

    monkeypatch.setattr(server, "_admin_login", _owner_login)
    marker = server._session_token_var.set("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature")
    try:
        headers = await server._admin_auth_headers()
    finally:
        server._session_token_var.reset(marker)

    assert headers == {"Authorization": "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"}


def test_a_forwarded_read_carries_the_visitors_token_in_sandbox_mode(
    client: TestClient, sandbox_on: None, upstream: list[httpx.Request]
) -> None:
    resp = client.patch(
        f"/api/transactions/{ENTITY_ID}/counterparty", json={"name": "ACME"}
    )

    assert resp.status_code == 200
    assert upstream[0].headers["authorization"] == "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9.test-signature"


# ---------------------------------------------------------------------------
# POST /api/sandbox/event
# ---------------------------------------------------------------------------


def test_the_share_event_is_one_structured_line(
    client: TestClient,
    sandbox_on: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="server")

    resp = client.post("/api/sandbox/event", json={"event": "share"})

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
    assert "sandbox_event event=share" in caplog.text


def test_the_company_switch_event_is_accepted(
    client: TestClient, sandbox_on: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="server")

    resp = client.post("/api/sandbox/event", json={"event": "company_switch"})

    assert resp.status_code == 200
    assert "sandbox_event event=company_switch" in caplog.text


def test_the_event_line_never_carries_an_email_or_token(
    client: TestClient, sandbox_on: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="server")

    client.post(
        "/api/sandbox/event",
        json={
            "event": "share",
            "email": "visitor@example.com",
            "token": "aa_session=secret-jwt",
        },
    )

    assert "visitor@example.com" not in caplog.text
    assert "secret-jwt" not in caplog.text


def test_an_unknown_event_is_refused(
    client: TestClient, sandbox_on: None
) -> None:
    resp = client.post("/api/sandbox/event", json={"event": "delete_everything"})

    assert resp.status_code == 400
    assert resp.json() == {"status": "error", "type": "invalid_event"}


def test_the_event_route_does_not_exist_outside_sandbox_mode(
    client: TestClient, sandbox_off: None
) -> None:
    resp = client.post("/api/sandbox/event", json={"event": "share"})

    assert resp.status_code == 404


def test_the_event_route_still_requires_a_session(sandbox_on: None) -> None:
    """The existing middleware gates every /api write, this one included."""
    anonymous = TestClient(server.app)

    resp = anonymous.post("/api/sandbox/event", json={"event": "share"})

    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# The served page — banner, hidden admin controls, share, expired panel
# ---------------------------------------------------------------------------


def test_the_served_page_has_the_sandbox_hooks(
    client: TestClient, sandbox_on: None
) -> None:
    body = client.get("/").text

    for dom_id in (
        "sandbox-banner",
        "share-btn",
        "sandbox-expired",
        "sandbox-expired-link",
    ):
        assert 'id="' + dom_id + '"' in body, dom_id

    # The bug button survives; it is the one support channel a visitor has.
    assert 'id="bug-btn"' in body
    assert 'onclick="openBugReport()"' in body


def test_the_reset_time_is_served_not_invented(
    client: TestClient, sandbox_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = client.get("/").text
    assert 'window.__AA_SANDBOX_RESET__ = "03:00 UTC";' in body
    assert "__AA_SANDBOX_RESET_VALUE__" not in body

    monkeypatch.setenv("SANDBOX_RESET_TIME", "04:30 UTC")
    assert 'window.__AA_SANDBOX_RESET__ = "04:30 UTC";' in client.get("/").text


def test_the_banner_sentence_names_the_reset_and_the_switcher() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    apply = html.split("function applySandboxUi() {", 1)[1].split("\n}", 1)[0]

    assert "Live sandbox — demo data is shared with other visitors" in apply
    assert "resets nightly at " in apply
    assert "Switch company (US / UK / EU) in the top bar." in apply
    # Built with textContent — the flag and the reset label are not HTML.
    assert "banner.textContent =" in apply
    assert "banner.innerHTML" not in apply


def test_the_admin_controls_are_hidden_not_disabled() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    apply = html.split("function applySandboxUi() {", 1)[1].split("\n}", 1)[0]
    hide_list = apply.split("].forEach", 1)[0]

    for dom_id in (
        "add-company-btn",
        "company-admin-btn",
        "settings-btn",
        "delete-company-btn",
    ):
        assert "'" + dom_id + "'" in hide_list, dom_id
    assert "el.style.display = 'none'" in apply

    # The bug button is not in the hidden set.
    assert "'bug-btn'" not in hide_list


def test_the_share_button_builds_the_exact_public_url() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    share = html.split("async function shareSandbox() {", 1)[1].split("\n}", 1)[0]

    assert (
        "sandboxSite() + '/?utm_source=sandbox&utm_medium=app&utm_campaign=share#sandbox'"
        in share
    )
    assert "navigator.share" in share
    assert "copySandboxLink(url)" in share
    assert "sandboxEvent('share')" in share
    assert "showSandboxNote(note)" in share
    # No visitor credential can enter a URL that only names the public site.
    assert "aa_session" not in share
    assert "location.hash" not in share
    assert "document.cookie" not in share


def test_the_share_button_is_revealed_only_in_sandbox_mode() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    apply = html.split("function applySandboxUi() {", 1)[1].split("\n}", 1)[0]
    assert "if (!window.__AA_SANDBOX__) return;" in apply
    assert "share.style.display = 'flex'" in apply
    # And it starts hidden in the static markup.
    assert 'class="topbar-pill sandbox-share" id="share-btn"' in html


def test_the_switch_reports_a_company_switch_event() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    handler = html.split("function onEntitySwitch(entityId) {", 1)[1].split(
        "\n}", 1
    )[0]

    assert "if (window.__AA_SANDBOX__) sandboxEvent('company_switch');" in handler
    assert "switchEntity(entityId);" in handler
    # The switcher is wired to it, and only in sandbox mode does it report.
    assert 'onchange="onEntitySwitch(this.value)"' in html


# ---------------------------------------------------------------------------
# 401 /api/session — expired panel, never the login overlay
# ---------------------------------------------------------------------------


def test_a_401_in_sandbox_mode_shows_the_expired_panel() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    ensure = html.split("async function ensureSession() {", 1)[1].split("\n}", 1)[0]

    assert "if (window.__AA_SANDBOX__) {" in ensure
    assert "showSandboxExpired();" in ensure
    # The normal path is kept for normal mode, after the sandbox branch.
    assert "showLogin(why.type === 'session_expired');" in ensure


def test_the_expired_panel_offers_the_site_link_and_not_a_password_form() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    expired = html.split("function showSandboxExpired() {", 1)[1].split("\n}", 1)[0]

    assert "panel.style.display = 'flex'" in expired
    assert "overlay.classList.remove('open')" in expired
    assert "This sandbox session has ended." in html
    assert "Use the link in your email, or ask for a new one." in html
    assert "sandboxSite() + '/#sandbox'" in html


def test_show_login_cannot_open_the_password_form_in_sandbox_mode() -> None:
    """Another path calling showLogin() must still not show the overlay."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    show = html.split("function showLogin(expired) {", 1)[1].split("\n}", 1)[0]

    guard = "if (window.__AA_SANDBOX__) { showSandboxExpired(); return; }"
    assert guard in show
    # The sandbox guard runs BEFORE the overlay is opened.
    assert show.index(guard) < show.index("classList.add('open')")


def test_normal_mode_keeps_the_working_login_overlay() -> None:
    client = TestClient(server.app)
    body = client.get("/").text

    # The flag is served false and the overlay markup is untouched.
    assert 'window.__AA_SANDBOX__ = "false" === "true";' in body
    assert 'id="login-overlay"' in body
    assert 'id="login-btn" onclick="doLogin()"' in body
    assert 'id="signup-btn" onclick="doSignup()"' in body
    assert 'id="auth-switch-btn" onclick="toggleAuthMode()"' in body
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    show = html.split("function showLogin(expired) {", 1)[1].split("\n}", 1)[0]
    # The overlay lookup is guarded, and only the closed -> open transition
    # opens it; a repeat call from the session poll returns before this line.
    assert "var overlay = document.getElementById('login-overlay');" in show
    assert "if (overlay.classList.contains('open')) return;" in show
    assert "overlay.classList.add('open');" in show
    assert "err.textContent = 'Your session expired — sign in again.';" in show


def test_the_sandbox_ui_is_applied_before_the_first_fetch() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    init = html.split("(async function init() {", 1)[1]
    before_first_fetch = init.split("loadInvoiceFilter();", 1)[0]

    assert "applySandboxUi();" in before_first_fetch
