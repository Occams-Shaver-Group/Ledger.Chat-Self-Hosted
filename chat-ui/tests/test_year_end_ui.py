"""Slice 7 — the Year end pane, its chat-ui proxies and its page logic.

Three boundaries are pinned here:

* the chat-ui proxy forwards every year-end / filing-period call to the API
  with the CALLER's session token, preserves upstream status + JSON detail
  (409 approval_required / close_blocked, 404 pack_not_built, 422), streams
  pack bytes with Content-Type/Content-Disposition, and refuses writes
  locally in sandbox mode;
* the page markup carries the Year end pane controls next to Reports, with
  no window.confirm/window.alert and no emoji icons in the pane;
* the page's own year-end functions (executed under node against a stub DOM
  and fetch) produce the expected periods, filing validation, checklist
  rendering, pack/superseded rendering and two-call approval flows.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"

TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJyb2xlIjoib3duZXIiLCJleHAiOjQxMDI0NDQ4MDB9."
    "test-signature"
)
ENTITY_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000a1"
CLOSE_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000b1"
FILING_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000c1"
REQUEST_ID = "3f2a1b4c-0000-4a2b-9c3d-0000000000d1"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def client() -> TestClient:
    return TestClient(server.app, cookies={"aa_session": TOKEN})


@pytest.fixture
def anonymous() -> TestClient:
    return TestClient(server.app)


@pytest.fixture
def upstream(monkeypatch):
    """Record every forwarded request; tests may set a custom responder."""
    captured: list[httpx.Request] = []
    state: dict = {"respond": None}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        responder = state["respond"]
        if responder is not None:
            return responder(request)
        return httpx.Response(200, json={"ok": True})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(server, "_upstream_client", http)
    return SimpleNamespace(requests=captured, state=state)


def _json_body(request: httpx.Request):
    return json.loads(request.content.decode("utf-8")) if request.content else None


# ---------------------------------------------------------------------------
# Proxy forwarding — method, path, query, body, caller token
# ---------------------------------------------------------------------------


def test_list_periods_forwards_get_query_and_token(client, upstream):
    resp = client.get(
        "/api/year-end/periods", params={"entity_id": ENTITY_ID}
    )

    assert resp.status_code == 200
    assert len(upstream.requests) == 1
    req = upstream.requests[0]
    assert req.method == "GET"
    assert req.url.path == "/api/v1/year-end/periods"
    assert req.url.params.get("entity_id") == ENTITY_ID
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in resp.text


def test_open_period_forwards_post_body_and_token(client, upstream):
    body = {"entity_id": ENTITY_ID, "year_ending": "2026-03-31"}

    resp = client.post("/api/year-end/periods", json=body)

    assert resp.status_code == 200
    req = upstream.requests[0]
    assert req.method == "POST"
    assert req.url.path == "/api/v1/year-end/periods"
    assert _json_body(req) == body
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in resp.text


def test_review_forwards_post_to_the_close_id(client, upstream):
    resp = client.post(f"/api/year-end/periods/{CLOSE_ID}/review")

    assert resp.status_code == 200
    req = upstream.requests[0]
    assert req.method == "POST"
    assert req.url.path == f"/api/v1/year-end/periods/{CLOSE_ID}/review"
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"


def test_close_forwards_post_and_keeps_approval_required_detail(
    client, upstream
):
    detail = {
        "type": "approval_required",
        "approval_request_id": REQUEST_ID,
        "message": "year-end close requires a second distinct owner or admin approval",
    }

    def respond(request):
        return httpx.Response(409, json={"detail": detail})

    upstream.state["respond"] = respond
    resp = client.post(f"/api/year-end/periods/{CLOSE_ID}/close")

    assert resp.status_code == 409
    assert resp.json() == {"detail": detail}
    req = upstream.requests[0]
    assert req.method == "POST"
    assert req.url.path == f"/api/v1/year-end/periods/{CLOSE_ID}/close"
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in resp.text


def test_close_keeps_close_blocked_detail_and_blockers(client, upstream):
    detail = {
        "type": "close_blocked",
        "message": "The fiscal year close is blocked by failed review checks",
        "blockers": ["one unposted draft journal", "prior year is not closed"],
    }

    def respond(request):
        return httpx.Response(409, json={"detail": detail})

    upstream.state["respond"] = respond
    resp = client.post(f"/api/year-end/periods/{CLOSE_ID}/close")

    assert resp.status_code == 409
    assert resp.json() == {"detail": detail}


def test_reopen_forwards_reason_body_and_preserves_status(client, upstream):
    body = {"reason": "Fix a misposted invoice"}

    resp = client.post(
        f"/api/year-end/periods/{CLOSE_ID}/reopen", json=body
    )

    assert resp.status_code == 200
    req = upstream.requests[0]
    assert req.method == "POST"
    assert req.url.path == f"/api/v1/year-end/periods/{CLOSE_ID}/reopen"
    assert _json_body(req) == body
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"


def test_pack_metadata_passes_through_404_pack_not_built(client, upstream):
    detail = {
        "type": "pack_not_built",
        "message": "no accounts pack has been built for close x",
    }

    def respond(request):
        return httpx.Response(404, json={"detail": detail})

    upstream.state["respond"] = respond
    resp = client.get(f"/api/year-end/periods/{CLOSE_ID}/pack")

    assert resp.status_code == 404
    assert resp.json() == {"detail": detail}
    assert upstream.requests[0].url.path == f"/api/v1/year-end/periods/{CLOSE_ID}/pack"


def test_pack_file_streams_bytes_headers_and_caller_token(client, upstream):
    payload = b"PK\x03\x04fake-zip-bytes"

    def respond(request):
        return httpx.Response(
            200,
            content=payload,
            headers={
                "content-type": "application/zip",
                "content-disposition": 'attachment; filename="accounts-pack.zip"',
            },
        )

    upstream.state["respond"] = respond
    resp = client.get(
        f"/api/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip"
    )

    assert resp.status_code == 200
    assert resp.content == payload
    assert resp.headers["content-type"].startswith("application/zip")
    assert (
        resp.headers["content-disposition"]
        == 'attachment; filename="accounts-pack.zip"'
    )
    req = upstream.requests[0]
    assert req.method == "GET"
    assert (
        req.url.path
        == f"/api/v1/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip"
    )
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"
    assert TOKEN not in resp.text
    assert TOKEN not in str(resp.headers)


def test_pack_file_error_keeps_json_status(client, upstream):
    detail = {
        "type": "pack_file_not_found",
        "message": "pack file 'missing.pdf' has no stored content",
    }

    def respond(request):
        return httpx.Response(404, json={"detail": detail})

    upstream.state["respond"] = respond
    resp = client.get(
        f"/api/year-end/periods/{CLOSE_ID}/pack/missing.pdf"
    )

    assert resp.status_code == 404
    assert resp.json() == {"detail": detail}


def test_filing_periods_list_create_and_update_forward(client, upstream):
    resp = client.get(f"/api/entities/{ENTITY_ID}/filing-periods")
    assert resp.status_code == 200
    req = upstream.requests[0]
    assert req.method == "GET"
    assert req.url.path == f"/api/v1/entities/{ENTITY_ID}/filing-periods"
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"

    create_body = {
        "regime": "uk_ct",
        "start_date": "2026-04-06",
        "end_date": "2027-04-05",
        "label": "CT accounting period 2026-04-06 to 2027-04-05",
        "statutory_reference": None,
    }
    resp = client.post(
        f"/api/entities/{ENTITY_ID}/filing-periods", json=create_body
    )
    assert resp.status_code == 200
    req = upstream.requests[1]
    assert req.method == "POST"
    assert req.url.path == f"/api/v1/entities/{ENTITY_ID}/filing-periods"
    assert _json_body(req) == create_body

    update_body = dict(create_body, label="Renamed CT period")
    resp = client.patch(
        f"/api/entities/{ENTITY_ID}/filing-periods/{FILING_ID}",
        json=update_body,
    )
    assert resp.status_code == 200
    req = upstream.requests[2]
    assert req.method == "PATCH"
    assert (
        req.url.path
        == f"/api/v1/entities/{ENTITY_ID}/filing-periods/{FILING_ID}"
    )
    assert _json_body(req) == update_body
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"


def test_filing_period_validation_error_passes_through(client, upstream):
    detail = {
        "type": "filing_period_invalid",
        "message": "uk_ct filing period cannot exceed 12 months",
    }

    def respond(request):
        return httpx.Response(422, json={"detail": detail})

    upstream.state["respond"] = respond
    resp = client.post(
        f"/api/entities/{ENTITY_ID}/filing-periods",
        json={
            "regime": "uk_ct",
            "start_date": "2026-04-06",
            "end_date": "2027-04-06",
            "label": "too long",
        },
    )

    assert resp.status_code == 422
    assert resp.json() == {"detail": detail}


def test_entity_patch_forwards_ard_and_fiscal_year_start(client, upstream):
    """The ARD field edits the entity via the existing entity PATCH proxy."""
    body = {
        "accounting_reference_date": "2027-03-31",
        "fiscal_year_start": "04-01",
    }

    resp = client.patch(f"/api/entities/{ENTITY_ID}", json=body)

    assert resp.status_code == 200
    req = upstream.requests[0]
    assert req.method == "PATCH"
    assert req.url.path == f"/api/v1/entities/{ENTITY_ID}"
    assert _json_body(req) == body
    assert req.headers.get("authorization") == f"Bearer {TOKEN}"


def test_year_end_upstream_unreachable_returns_502(client, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("no route to host", request=request)

    monkeypatch.setattr(
        server,
        "_upstream_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    resp = client.get(
        "/api/year-end/periods", params={"entity_id": ENTITY_ID}
    )

    assert resp.status_code == 502
    assert resp.json()["type"] == "upstream_unreachable"


# ---------------------------------------------------------------------------
# Auth and sandbox guards
# ---------------------------------------------------------------------------


_AUTH_ROUTES = [
    ("get", "/api/year-end/periods", None),
    ("post", "/api/year-end/periods", {"entity_id": ENTITY_ID, "year_ending": "2026-03-31"}),
    ("post", f"/api/year-end/periods/{CLOSE_ID}/review", None),
    ("post", f"/api/year-end/periods/{CLOSE_ID}/close", None),
    ("post", f"/api/year-end/periods/{CLOSE_ID}/reopen", {"reason": "Fix"}),
    ("get", f"/api/year-end/periods/{CLOSE_ID}/pack", None),
    ("get", f"/api/year-end/periods/{CLOSE_ID}/pack/accounts-pack.zip", None),
    ("get", f"/api/entities/{ENTITY_ID}/filing-periods", None),
    ("post", f"/api/entities/{ENTITY_ID}/filing-periods", {"regime": "uk_ct"}),
    ("patch", f"/api/entities/{ENTITY_ID}/filing-periods/{FILING_ID}", {"label": "x"}),
]


@pytest.mark.parametrize("method,path,body", _AUTH_ROUTES)
def test_year_end_routes_require_a_session(
    anonymous, upstream, method, path, body
):
    kwargs = {"json": body} if body is not None else {}
    resp = getattr(anonymous, method)(path, **kwargs)

    assert resp.status_code == 401
    assert resp.json() == {"status": "error", "type": "unauthenticated"}
    assert upstream.requests == []


_YEAR_END_WRITES = [
    ("post", "/api/year-end/periods", {"entity_id": ENTITY_ID, "year_ending": "2026-03-31"}),
    ("post", f"/api/year-end/periods/{CLOSE_ID}/review", None),
    ("post", f"/api/year-end/periods/{CLOSE_ID}/close", None),
    ("post", f"/api/year-end/periods/{CLOSE_ID}/reopen", {"reason": "Fix"}),
    ("post", f"/api/entities/{ENTITY_ID}/filing-periods", {"regime": "uk_ct"}),
    ("patch", f"/api/entities/{ENTITY_ID}/filing-periods/{FILING_ID}", {"label": "x"}),
]


@pytest.mark.parametrize("method,path,body", _YEAR_END_WRITES)
def test_year_end_writes_are_refused_locally_in_sandbox(
    client, upstream, monkeypatch, method, path, body
):
    monkeypatch.setenv("SANDBOX_MODE", "1")
    kwargs = {"json": body} if body is not None else {}
    resp = getattr(client, method)(path, **kwargs)

    assert resp.status_code == 403
    assert resp.json() == {"status": "error", "type": "sandbox_read_only"}
    assert upstream.requests == []


def test_year_end_reads_forward_in_sandbox(client, upstream, monkeypatch):
    monkeypatch.setenv("SANDBOX_MODE", "1")

    resp = client.get(
        "/api/year-end/periods", params={"entity_id": ENTITY_ID}
    )

    assert resp.status_code == 200
    assert len(upstream.requests) == 1
    assert upstream.requests[0].headers.get("authorization") == f"Bearer {TOKEN}"


# ---------------------------------------------------------------------------
# Page markup and static safety
# ---------------------------------------------------------------------------


def _read_html() -> str:
    return CHATUI_INDEX.read_text(encoding="utf-8")


def _between(html: str, start_marker: str, end_marker: str) -> str:
    start = html.index(start_marker)
    end = html.index(end_marker, start)
    return html[start:end]


def _year_end_markup(html: str) -> str:
    return _between(
        html, "<!-- ═══════════ YEAR END PANE", "<!-- /YEAR END PANE -->"
    )


def _year_end_modals(html: str) -> str:
    return _between(
        html, "<!-- ═══════════ YEAR END MODALS", "<!-- /YEAR END MODALS -->"
    )


def _year_end_js(html: str) -> str:
    return _between(
        html,
        "//  YEAR END (Slice 7)",
        "// /YEAR END",
    )


_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]"
)


def test_year_end_tab_and_controls_exist_next_to_reports():
    html = _read_html()
    pane = _year_end_markup(html)
    modals = _year_end_modals(html)
    combined = pane + modals

    assert 'id="right-stack"' in html
    assert 'id="tab-reports"' in html
    assert 'id="tab-year-end"' in html
    assert 'id="reports-pane"' in html
    assert 'id="year-end-pane"' in html
    assert 'onclick="showRightPane(\'year-end\')"' in html
    assert "Financial Reports" in html
    assert "Year end" in combined

    for control_id in (
        "ye-ard-input",
        "ye-ard-save",
        "ye-fiscal-start",
        "ye-year-ending",
        "ye-open-period-btn",
        "ye-period-select",
        "ye-period-details",
        "ye-status-chip",
        "ye-review-btn",
        "ye-review-result",
        "ye-close-btn",
        "ye-pack-btn",
        "ye-pack-file",
        "ye-pack-superseded",
        "ye-pack-version",
        "ye-reopen-btn",
        "ye-filing-list",
        "ye-filing-form",
        "ye-filing-regime",
        "ye-filing-start",
        "ye-filing-end",
        "ye-filing-label",
        "ye-filing-reference",
        "ye-close-overlay",
        "ye-close-confirm",
        "ye-reopen-overlay",
        "ye-reopen-reason",
        "ye-reopen-confirm-text",
        "ye-reopen-confirm",
    ):
        # ye-pack-file is a family prefix; assert the real ids separately.
        if control_id == "ye-pack-file":
            assert 'id="ye-pack-files"' in combined
            continue
        assert f'id="{control_id}"' in combined, control_id

    # No window.confirm / window.alert in the year-end markup or JS.
    for region in (combined, _year_end_js(html)):
        assert "window.confirm" not in region
        assert "window.alert" not in region
        assert re.search(r"(?<![\w.])(confirm|alert)\s*\(", region) is None

    # No emoji icons in the new pane, modals or JS strings.
    assert _EMOJI_RE.search(pane) is None
    assert _EMOJI_RE.search(modals) is None
    assert _EMOJI_RE.search(_year_end_js(html)) is None


def test_year_end_js_references_every_endpoint_and_behaviour():
    js = _year_end_js(_read_html())

    for needle in (
        "/api/year-end/periods?entity_id=",
        "'/api/year-end/periods'",
        "/review",
        "/close",
        "/reopen",
        "/pack",
        "/api/entities/",
        "/filing-periods",
        "accounting_reference_date",
        "fiscal_year_start",
        "pack_superseded_at",
        "approval_required",
        "second_approver_required",
        "close_blocked",
        "pack_not_built",
        "superseded",
        "esc(",
        "textContent",
    ):
        assert needle in js, needle


def test_year_end_markup_has_accessible_labels_and_modals():
    html = _read_html()
    combined = _year_end_markup(html) + _year_end_modals(html)

    assert 'role="tablist"' in html
    assert 'role="tab"' in html
    assert 'role="dialog"' in combined
    assert 'aria-modal="true"' in combined
    assert 'role="alert"' in combined
    for needle in (
        'for="ye-ard-input"',
        'for="ye-year-ending"',
        'for="ye-period-select"',
        'for="ye-filing-regime"',
        'for="ye-filing-start"',
        'for="ye-filing-end"',
        'for="ye-filing-label"',
        'for="ye-filing-reference"',
        'for="ye-reopen-reason"',
        'for="ye-reopen-confirm-text"',
    ):
        assert needle in combined, needle
    assert "font-variant-numeric:tabular-nums" in html
    assert "@media (max-width:600px)" in html


# ---------------------------------------------------------------------------
# Page logic executed under node
# ---------------------------------------------------------------------------


def _node() -> str:
    found = shutil.which("node")
    if found:
        return found
    candidates = sorted(
        glob.glob(os.path.expanduser("~/.nvm/versions/node/*/bin/node")),
        reverse=True,
    )
    if candidates:
        return candidates[0]
    pytest.skip("node not installed")


def _run(body: str) -> str:
    result = subprocess.run(
        [_node(), "-e", body], capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


_PAGE_STUBS = r"""
var dom = {};
function mkEl(id) {
  if (!dom[id]) {
    var el = {
      id: id, style: {}, innerHTML: '', textContent: '', className: '',
      value: '', disabled: false, href: '', attrs: {}
    };
    var set = {};
    el.classList = {
      add: function(c) { set[c] = true; },
      remove: function(c) { delete set[c]; },
      toggle: function(c, on) { if (on) set[c] = true; else delete set[c]; },
      contains: function(c) { return !!set[c]; }
    };
    el.setAttribute = function(k, v) { el.attrs[k] = String(v); };
    el.getAttribute = function(k) { return el.attrs[k] === undefined ? null : el.attrs[k]; };
    el.removeAttribute = function(k) { delete el.attrs[k]; };
    el.focus = function() {};
    dom[id] = el;
  }
  return dom[id];
}
var document = {
  getElementById: mkEl,
  querySelectorAll: function() { return []; },
  createElement: function() { return mkEl('__created__'); }
};
var window = { crypto: null };
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}
function fmtMoney(v) { return String(v); }
function defaultIsoDate() { return '2026-12-17'; }
var AppState = { entityId: null };
var _apiEntitiesCache = null;
function currentEntity() { return null; }
var __loadYearEndCalls = [];
"""


def _run_year_end(body: str) -> str:
    html = _read_html()
    js = _year_end_js(html)
    return _run(_PAGE_STUBS + "\n" + js + "\n" + body)


_CHECK = "function check(cond, msg) { if (!cond) throw new Error(msg); }\n"


def test_node_logic_periods_errors_filing_and_pack_helpers():
    body = (
        _CHECK
        + r"""
var p = yePeriodForYearEnding('04-06', '2027-04-05');
check(p && p.start === '2026-04-06' && p.end === '2027-04-05' && p.aligned === true, 'aligned period');
var p2 = yePeriodForYearEnding('04-06', '2027-04-04');
check(p2 && p2.start === '2026-04-06' && p2.end === '2027-04-05' && p2.aligned === false, 'misaligned period');
check(yeDefaultYearEnding('04-06', '2026-12-17') === '2027-04-05', 'default future end');
check(yeDefaultYearEnding('04-06', '2027-04-06') === '2028-04-05', 'default rolls year');
check(yeDefaultYearEnding('01-01', '2026-12-31') === '2026-12-31', 'default calendar year');
check(yeFiscalStartForArd('2026-03-31') === '04-01', 'ard to fys');
check(yeFiscalStartForArd('2026-12-31') === '01-01', 'ard year roll');
check(yeFiscalStartForArd('2024-02-29') === '03-01', 'ard leap day');

var info = yeErrorInfo({ detail: { type: 'approval_required', approval_request_id: 'req-1', message: 'needs approval' } }, 409);
check(info.type === 'approval_required' && info.requestId === 'req-1', 'approval error info');
var txt = yeApprovalMessage(info, 'Close year');
check(txt.indexOf('Awaiting second owner/admin approval') >= 0, 'approval wording');
check(txt.indexOf('req-1') >= 0 && txt.indexOf('Close year') >= 0, 'approval id/action');
check(yeErrorText(info, 'Close year') === txt, 'error text uses approval wording');

var blocked = yeErrorInfo({ detail: { type: 'close_blocked', message: 'blocked', blockers: ['draft 1', 'prior year'] } }, 409);
check(blocked.blockers.length === 2, 'blockers parsed');
check(yeErrorText(blocked, 'Close year').indexOf('draft 1') >= 0, 'blocker shown');

var second = yeErrorInfo({ detail: { type: 'second_approver_required', message: 'no' } }, 403);
check(yeErrorText(second, 'Close year').indexOf('second distinct owner or admin') >= 0, 'second approver');

var validation = yeErrorInfo({ detail: [{ loc: ['body', 'start_date'], msg: 'invalid date' }] }, 422);
check(validation.message.indexOf('start_date: invalid date') >= 0, 'validation array');

var sandbox = yeErrorInfo({ status: 'error', type: 'sandbox_read_only' }, 403);
check(sandbox.type === 'sandbox_read_only', 'sandbox type');
check(yeErrorText(sandbox, 'Close year').indexOf('disabled in the live sandbox') >= 0, 'sandbox text');

check(yeValidateFilingForm({ regime: 'uk_ct', start_date: '2026-04-06', end_date: '2027-04-05', label: 'CT' }) === null, 'valid uk_ct');
check(yeValidateFilingForm({ regime: 'uk_ct', start_date: '2026-04-06', end_date: '2027-04-06', label: 'CT' }).indexOf('12 months') >= 0, 'uk_ct max');
check(yeValidateFilingForm({ regime: 'uk_income_tax', start_date: '2026-04-06', end_date: '2027-04-05', label: 'IT' }) === null, 'valid uk_income_tax');
check(yeValidateFilingForm({ regime: 'uk_income_tax', start_date: '2026-04-05', end_date: '2027-04-05', label: 'IT' }).indexOf('6 April') >= 0, 'uk_income_tax start');
check(yeValidateFilingForm({ regime: 'uk_income_tax', start_date: '2026-04-06', end_date: '2027-04-04', label: 'IT' }).indexOf('5 April') >= 0, 'uk_income_tax end');
check(yeValidateFilingForm({ regime: 'custom', start_date: '2026-01-01', end_date: '2026-12-31', label: 'Custom' }) === null, 'valid custom');
check(yeValidateFilingForm({ regime: 'uk_ct', start_date: '2026-04-06', end_date: '2026-04-05', label: 'CT' }).indexOf('on or after') >= 0, 'date order');
check(yeValidateFilingForm({ regime: '', start_date: '2026-01-01', end_date: '2026-12-31', label: 'X' }).indexOf('regime') >= 0, 'regime required');
check(yeValidateFilingForm({ regime: 'uk_ct', start_date: '2026-01-01', end_date: '2026-12-31', label: '' }).indexOf('label') >= 0, 'label required');

check(yeFormatBytes(512) === '512 B', 'bytes B');
check(yeFormatBytes(2048) === '2.0 KB', 'bytes KB');
check(yeFormatBytes(1048576) === '1.0 MB', 'bytes MB');
check(yeFormatBytes(-1) === '—', 'bytes negative');
check(yePackUrl('p1', 'accounts-pack.zip') === '/api/year-end/periods/p1/pack/accounts-pack.zip', 'pack url');
check(yePackUrl('p 1', 'a b.txt').indexOf('p%201') >= 0, 'pack url encoding');
check(yeZipFilename({ files: [{ filename: 'a.txt' }, { filename: 'out.zip' }] }) === 'out.zip', 'zip fallback');
check(yeZipFilename({ files: [{ filename: 'accounts-pack.zip' }] }) === 'accounts-pack.zip', 'zip exact');
check(yeFilingMatchesPeriod({ start_date: '2026-04-06', end_date: '2027-04-05' }, { fiscal_year_start: '2026-04-06', fiscal_year_end: '2027-04-05' }) === true, 'filing match');
check(yeFilingMatchesPeriod({ start_date: '2026-04-06', end_date: '2027-04-05' }, { fiscal_year_start: '2026-04-06', fiscal_year_end: '2027-04-04' }) === false, 'filing mismatch');
check(yeStatusLabel('review') === 'In review', 'status label');
console.log('ok');
"""
    )
    assert _run_year_end(body) == "ok"


def test_node_render_pack_shows_superseded_and_escapes_server_values():
    body = (
        _CHECK
        + r"""
YearEndState.periods = [{ id: 'p1', status: 'reopened', pack_superseded_at: '2026-12-17T10:00:00Z' }];
YearEndState.periodId = 'p1';
yeRenderPack({
  close_id: 'p1',
  period: 'year ending 2026-03-31',
  pack_version: 2,
  superseded: true,
  files: [
    { filename: '<img src=x onerror=evil()>', content_type: 'text/plain', bytes: 2048, sha256: 'a'.repeat(64) },
    { filename: 'accounts-pack.zip', content_type: 'application/zip', bytes: 4096, sha256: 'b'.repeat(64) }
  ]
}, { id: 'p1', pack_superseded_at: '2026-12-17T10:00:00Z' });

var banner = mkEl('ye-pack-superseded');
check(banner.style.display === '', 'superseded banner visible');
check(banner.textContent.indexOf('Pack superseded') >= 0, 'superseded banner text');
check(banner.textContent.indexOf('do not file') >= 0, 'superseded warning');
check(mkEl('ye-pack-version').textContent.indexOf('Pack version 2') >= 0, 'pack version');
check(mkEl('ye-pack-zip').href === '/api/year-end/periods/p1/pack/accounts-pack.zip', 'zip link');
var html = mkEl('ye-pack-files').innerHTML;
check(html.indexOf('<img') === -1, 'xss escaped in filename');
check(html.indexOf('&lt;img src=x onerror=evil()&gt;') >= 0, 'escaped filename present');
check(html.indexOf('sha256 ' + 'a'.repeat(64)) >= 0, 'sha256 shown');
check(html.indexOf('2.0 KB') >= 0 && html.indexOf('4.0 KB') >= 0, 'sizes shown');
check(html.indexOf('accounts-pack.zip') >= 0, 'zip listed');
check(html.indexOf('/api/year-end/periods/p1/pack/accounts-pack.zip') >= 0, 'download link present');

yeRenderPack({ close_id: 'p1', pack_version: 1, superseded: false, files: [] }, { id: 'p1' });
check(mkEl('ye-pack-superseded').style.display === 'none', 'banner hidden when current');
check(mkEl('ye-pack-status').textContent.indexOf('No pack files') >= 0, 'empty pack message');
console.log('ok');
"""
    )
    assert _run_year_end(body) == "ok"


def test_node_render_review_separates_blocking_warning_and_escapes():
    body = (
        _CHECK
        + r"""
yeRenderReview({ close_id: 'p1', ok: false, checks: [
  { key: 'draft_journals', severity: 'blocking', ok: false, message: '<script>alert(1)</script> draft' },
  { key: 'open_vat_periods', severity: 'warning', ok: false, message: 'VAT period is open' },
  { key: 'retained_earnings', severity: 'blocking', ok: true, message: 'retained earnings account ready' }
]});
var html = mkEl('ye-review-result').innerHTML;
check(html.indexOf('Blocking (1)') >= 0, 'blocking section');
check(html.indexOf('Warnings (1)') >= 0, 'warnings section');
check(html.indexOf('Passed (1)') >= 0, 'passed section');
check(html.indexOf('Cannot close yet') >= 0, 'blocking summary');
check(html.indexOf('<script>') === -1, 'xss escaped');
check(html.indexOf('&lt;script&gt;') >= 0, 'escaped message present');
check(html.indexOf('ye-check blocking') >= 0 && html.indexOf('ye-check warning') >= 0, 'check classes');
console.log('ok');
"""
    )
    assert _run_year_end(body) == "ok"


def test_node_close_two_call_approval_required_flow():
    body = (
        _CHECK
        + r"""
async function run() {
  YearEndState.periods = [{ id: 'p1', status: 'open', fiscal_year_start: '2026-04-06', fiscal_year_end: '2027-04-05' }];
  YearEndState.periodId = 'p1';
  var calls = [];
  var responses = [
    { ok: false, status: 409, body: { detail: { type: 'approval_required', approval_request_id: 'req-9', message: 'second approval required' } } },
    { ok: true, status: 200, body: { id: 'p1', status: 'closed', fiscal_year_end: '2027-04-05' } }
  ];
  global.fetch = async function(url, opts) {
    calls.push({ url: url, opts: opts || {} });
    var r = responses.shift();
    return { ok: r.ok, status: r.status, json: async function() { return r.body; } };
  };
  loadYearEnd = async function(id) { __loadYearEndCalls.push(id); };
  mkEl('ye-close-overlay').classList.add('open');
  mkEl('ye-close-confirm').disabled = false;

  await yeConfirmClose();
  check(calls.length === 1, 'first close call made');
  check(calls[0].url === '/api/year-end/periods/p1/close', 'close url');
  check(calls[0].opts.method === 'POST', 'close POST');
  check(mkEl('ye-close-error').textContent.indexOf('Awaiting second owner/admin approval') >= 0, 'awaiting message');
  check(mkEl('ye-close-error').textContent.indexOf('req-9') >= 0, 'request id shown');
  check(mkEl('ye-close-error').getAttribute('data-approval-request') === 'req-9', 'request id attributed');
  check(mkEl('ye-close-overlay').classList.contains('open') === true, 'dialog stays open');
  check(mkEl('ye-close-confirm').disabled === false, 'retry enabled');

  await yeConfirmClose();
  check(calls.length === 2, 'second close call made');
  check(calls[1].url === '/api/year-end/periods/p1/close', 'retry same route');
  check(mkEl('ye-close-overlay').classList.contains('open') === false, 'dialog closed on success');
  check(__loadYearEndCalls.length === 1 && __loadYearEndCalls[0] === 'p1', 'period reloaded');
  check(mkEl('ye-period-status').textContent.indexOf('closed and locked') >= 0, 'closed status shown');
  console.log('ok');
}
run().catch(function(e) { console.error(e.stack || e.message); process.exit(1); });
"""
    )
    assert _run_year_end(body) == "ok"


def test_node_reopen_requires_typed_confirmation_and_handles_approval():
    body = (
        _CHECK
        + r"""
async function run() {
  YearEndState.periods = [{ id: 'p1', status: 'closed', fiscal_year_start: '2026-04-06', fiscal_year_end: '2027-04-05' }];
  YearEndState.periodId = 'p1';

  mkEl('ye-reopen-reason').value = 'Fix a misposted invoice';
  mkEl('ye-reopen-confirm-text').value = '';
  yeReopenInputChanged();
  check(mkEl('ye-reopen-confirm').disabled === true, 'reason alone is not enough');
  mkEl('ye-reopen-confirm-text').value = 'reopen';
  yeReopenInputChanged();
  check(mkEl('ye-reopen-confirm').disabled === false, 'typed REOPEN enables');

  var calls = [];
  var responses = [
    { ok: false, status: 409, body: { detail: { type: 'approval_required', approval_request_id: 'req-10', message: 'second approval required' } } },
    { ok: true, status: 200, body: { id: 'p1', status: 'reopened', reopen_reason: 'Fix a misposted invoice' } }
  ];
  global.fetch = async function(url, opts) {
    calls.push({ url: url, opts: opts || {} });
    var r = responses.shift();
    return { ok: r.ok, status: r.status, json: async function() { return r.body; } };
  };
  loadYearEnd = async function(id) { __loadYearEndCalls.push(id); };
  mkEl('ye-reopen-overlay').classList.add('open');
  mkEl('ye-reopen-confirm').disabled = false;

  await yeConfirmReopen();
  check(calls.length === 1, 'first reopen call');
  check(calls[0].url === '/api/year-end/periods/p1/reopen', 'reopen url');
  check(calls[0].opts.method === 'POST', 'reopen POST');
  check(JSON.parse(calls[0].opts.body).reason === 'Fix a misposted invoice', 'reason sent');
  check(mkEl('ye-reopen-error').textContent.indexOf('Awaiting second owner/admin approval') >= 0, 'approval message');
  check(mkEl('ye-reopen-error').textContent.indexOf('req-10') >= 0, 'request id shown');
  check(mkEl('ye-reopen-overlay').classList.contains('open') === true, 'dialog stays open');
  check(mkEl('ye-reopen-confirm').disabled === false, 'retry enabled');

  await yeConfirmReopen();
  check(calls.length === 2, 'second reopen call');
  check(mkEl('ye-reopen-overlay').classList.contains('open') === false, 'dialog closed on success');
  check(__loadYearEndCalls.length === 1 && __loadYearEndCalls[0] === 'p1', 'reloaded after reopen');
  check(mkEl('ye-period-status').textContent.indexOf('reopened') >= 0, 'reopened status shown');
  console.log('ok');
}
run().catch(function(e) { console.error(e.stack || e.message); process.exit(1); });
"""
    )
    assert _run_year_end(body) == "ok"
