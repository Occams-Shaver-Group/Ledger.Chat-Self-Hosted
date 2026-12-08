"""The JEV block in the Settings modal, executed under node.

The page functions are extracted by signature and run against a stub DOM and
``fetch``. The tests assert what the page actually requests and renders: the
load call, the source line, a placeholder (never a key) for a saved key, the
save body, and the error text when the proxy refuses.
"""

from __future__ import annotations

import glob
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"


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


def _function_source(html: str, signature: str) -> str:
    start = html.index(signature)
    brace = html.index("{", start)
    depth = 0
    for i in range(brace, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                return html[start : i + 1]
    raise AssertionError(f"unbalanced braces after {signature!r}")


_SETTINGS_FUNCTIONS = (
    "function jevSourceLabel(",
    "window.openSettings = async function()",
    "window.saveSettings = async function()",
)

_PAGE_STUBS = """
var calls = [];
var routes = {};
var dom = {};
function mkEl(id) {
  if (!dom[id]) {
    var el = {
      id: id, style: {}, innerHTML: '', textContent: '', className: '',
      value: '', placeholder: '', disabled: false, checked: false, options: [],
      __open: false
    };
    el.classList = {
      contains: function(){ return el.__open; },
      add: function(){ el.__open = true; },
      remove: function(){ el.__open = false; }
    };
    dom[id] = el;
  }
  return dom[id];
}
var document = {
  getElementById: mkEl,
  querySelector: function(){ return mkEl('__savebtn'); },
  querySelectorAll: function(){ return []; },
  createElement: function(){ return mkEl('__created__'); }
};
var window = {};
function fetch(url, opts) {
  calls.push({ url: url, opts: opts || {} });
  var route = routes[url];
  if (typeof route === 'function') route = route(url, opts || {});
  if (!route) return Promise.reject(new Error('no route for ' + url));
  return Promise.resolve({
    ok: route.ok !== false,
    status: route.status || 200,
    json: function(){ return Promise.resolve(route.body || {}); }
  });
}
function esc(v){ return String(v == null ? '' : v); }
function checkBackend(){}
function setTimeout(){}
"""

_LOAD_ROUTES = """
routes = {
  '/api/account': { body: {
    api_base_url: 'http://accounting-api:8000',
    backend_configured: true,
    runtime_api_url_override: false
  }},
  '/api/llm-config': { body: {
    api_url: 'https://api.deepseek.com/v1/chat/completions',
    model: 'deepseek-flash',
    has_key: false,
    api_key: '',
    key_source: 'config'
  }},
  '/api/approval-settings': { body: {
    dual_approval_enabled: false,
    dual_approval_threshold_pence: 50000,
    available_approvers: 2,
    effective_max_levels: 2
  }},
  '/api/session': { body: { user: { email: 'owner@example.test' } } },
  '/api/jev-config': { body: {
    api_url: 'https://typesafe.example/decisions',
    model: '~typesafe/jev-alt',
    has_key: true,
    api_key: 'jev-secr***',
    key_source: 'settings'
  }}
};
"""


def _load_source(html: str) -> str:
    return "\n".join(
        _function_source(html, signature) for signature in _SETTINGS_FUNCTIONS
    )


def _fail(message: str) -> str:
    return f"if (!({message})) throw new Error({json.dumps(message)});\n"


# ---------------------------------------------------------------------------
# Markup
# ---------------------------------------------------------------------------


def test_the_safety_model_block_exists_before_approval_settings() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    for element_id in (
        "settings-jev-url",
        "settings-jev-model",
        "settings-jev-key",
        "settings-jev-clear",
        "settings-jev-source",
        "settings-jev-hint",
    ):
        assert f'id="{element_id}"' in html

    safety = html.index("Safety model (JEV)")
    assert html.index('id="settings-llm-key"') < safety
    assert safety < html.index('id="settings-dual-approval"')
    # The key is a password input and the browser may not autofill it.
    key_at = html.index('id="settings-jev-key"')
    key_input = html[html.rfind("<", 0, key_at) : html.index(">", key_at) + 1]
    assert 'type="password"' in key_input
    assert 'autocomplete="off"' in key_input


# ---------------------------------------------------------------------------
# Load
# ---------------------------------------------------------------------------


def test_opening_settings_loads_and_names_the_saved_source() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _PAGE_STUBS
        + _LOAD_ROUTES
        + _load_source(html)
        + "\n"
        + "window.openSettings().then(function(){\n"
        + _fail("calls.some(function(c){ return c.url === '/api/jev-config'; })")
        + _fail("mkEl('settings-jev-url').value === 'https://typesafe.example/decisions'")
        + _fail("mkEl('settings-jev-model').value === '~typesafe/jev-alt'")
        + _fail("mkEl('settings-jev-url').disabled === false")
        + _fail("mkEl('settings-jev-model').disabled === false")
        + _fail("mkEl('settings-jev-key').disabled === false")
        + _fail("mkEl('settings-jev-clear').disabled === false")
        # A saved key is shown as a placeholder, never as a value.
        + _fail("mkEl('settings-jev-key').value === ''")
        + _fail("mkEl('settings-jev-key').placeholder.indexOf('••••••••') >= 0")
        + _fail("mkEl('settings-jev-source').textContent === 'Saved in Settings'")
        + _fail("mkEl('settings-jev-hint').textContent.indexOf('fail closed') >= 0")
        + _fail("mkEl('settings-jev-clear').checked === false")
        # The masked value from the API is not copied into the DOM either.
        + "Object.keys(dom).forEach(function(k){\n"
        + "  if (String(dom[k].value).indexOf('jev-secr') >= 0) throw new Error('key rendered');\n"
        + "  if (String(dom[k].placeholder).indexOf('jev-secr') >= 0) throw new Error('key rendered');\n"
        + "});\n"
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


def test_source_labels_are_plain_english() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _PAGE_STUBS
        + _load_source(html)
        + "\n"
        + _fail("jevSourceLabel('settings') === 'Saved in Settings'")
        + _fail("jevSourceLabel('environment') === 'From environment'")
        + _fail("jevSourceLabel('katra-vault') === 'Managed by Katra Vault'")
        + _fail("jevSourceLabel('none') === 'Not configured'")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_a_failed_load_disables_the_fields_and_says_why() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _PAGE_STUBS
        + _LOAD_ROUTES
        + _load_source(html)
        + "\n"
        + "routes['/api/jev-config'] = { ok: false, status: 502, body: "
        + "{ message: 'accounting API unreachable' } };\n"
        + "window.openSettings().then(function(){\n"
        + _fail("mkEl('settings-jev-url').disabled === true")
        + _fail("mkEl('settings-jev-model').disabled === true")
        + _fail("mkEl('settings-jev-key').disabled === true")
        + _fail("mkEl('settings-jev-clear').disabled === true")
        + _fail("mkEl('settings-jev-url').value === ''")
        + _fail("mkEl('settings-jev-key').value === ''")
        + _fail("mkEl('settings-jev-source').textContent.indexOf('unreachable') >= 0")
        + _fail("mkEl('settings-jev-source').textContent.indexOf('Unavailable') >= 0")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Save
# ---------------------------------------------------------------------------


def _save_body(html: str, extra: str) -> str:
    return (
        _PAGE_STUBS
        + _load_source(html)
        + "\n"
        + "mkEl('settings-api-url').value = '';\n"
        + "mkEl('settings-llm-url').value = '';\n"
        + "mkEl('settings-llm-model').value = '';\n"
        + "mkEl('settings-llm-key').value = '';\n"
        + extra
        + "window.saveSettings().then(function(){\n"
    )


def test_save_sends_a_newly_typed_key_with_url_and_model() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _save_body(
            html,
            "routes['/api/jev-config'] = { body: { status: 'ok', jev: {} } };\n"
            "mkEl('settings-jev-url').value = 'https://typesafe.example/decisions';\n"
            "mkEl('settings-jev-model').value = '~typesafe/jev-alt';\n"
            "mkEl('settings-jev-key').value = 'jev-new-key-123456';\n"
            "mkEl('settings-jev-key').disabled = false;\n"
            "mkEl('settings-jev-clear').checked = false;\n",
        )
        + _fail("calls.length === 1")
        + _fail("calls[0].url === '/api/jev-config'")
        + _fail("calls[0].opts.method === 'POST'")
        + "var sent = JSON.parse(calls[0].opts.body);\n"
        + _fail("sent.jev_api_url === 'https://typesafe.example/decisions'")
        + _fail("sent.jev_model === '~typesafe/jev-alt'")
        + _fail("sent.jev_api_key === 'jev-new-key-123456'")
        + _fail("sent.clear_jev_api_key === undefined")
        + _fail("mkEl('saved-msg').textContent === 'Saved ✓'")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


def test_save_omits_an_unchanged_url_and_model() -> None:
    """A start-up-only private endpoint must not be re-validated on every save."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _save_body(
            html,
            "routes['/api/jev-config'] = { body: { status: 'ok', jev: {} } };\n"
            "window._jevConfigLoaded = {\n"
            "  url: 'http://jev.internal:8080/decisions',\n"
            "  model: '~typesafe/jev-alt'\n"
            "};\n"
            "mkEl('settings-jev-url').value = 'http://jev.internal:8080/decisions';\n"
            "mkEl('settings-jev-model').value = '~typesafe/jev-alt';\n"
            "mkEl('settings-jev-key').value = 'jev-new-key-123456';\n"
            "mkEl('settings-jev-key').disabled = false;\n",
        )
        + _fail("calls.length === 1")
        + "var sent = JSON.parse(calls[0].opts.body);\n"
        + _fail("sent.jev_api_url === undefined")
        + _fail("sent.jev_model === undefined")
        + _fail("sent.jev_api_key === 'jev-new-key-123456'")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


def test_save_does_not_send_an_empty_or_masked_key_and_can_clear() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _save_body(
            html,
            "routes['/api/jev-config'] = { body: { status: 'ok', jev: {} } };\n"
            "mkEl('settings-jev-url').value = 'https://typesafe.example/decisions';\n"
            "mkEl('settings-jev-model').value = '~typesafe/jev-alt';\n"
            "mkEl('settings-jev-key').value = '••••••••';\n"
            "mkEl('settings-jev-key').disabled = false;\n"
            "mkEl('settings-jev-clear').checked = true;\n",
        )
        + _fail("calls.length === 1")
        + "var sent = JSON.parse(calls[0].opts.body);\n"
        + _fail("sent.jev_api_key === undefined")
        + _fail("sent.clear_jev_api_key === true")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


def test_save_does_not_post_jev_fields_when_the_load_failed() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _save_body(
            html,
            "mkEl('settings-jev-url').disabled = true;\n"
            "mkEl('settings-jev-url').value = '';\n",
        )
        + _fail("calls.length === 0")
        + _fail("mkEl('saved-msg').textContent === 'Saved ✓'")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


def test_save_surfaces_the_proxy_error_instead_of_success() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _save_body(
            html,
            "routes['/api/jev-config'] = { ok: false, status: 422, body: {\n"
            "  status: 'error', type: 'invalid_jev_config',\n"
            "  message: 'api_url must not target a loopback, private or metadata host'\n"
            "} };\n"
            "mkEl('settings-jev-url').value = 'http://127.0.0.1:9000/decisions';\n"
            "mkEl('settings-jev-model').value = '~typesafe/jev-alt';\n"
            "mkEl('settings-jev-key').value = '';\n"
            "mkEl('settings-jev-key').disabled = false;\n",
        )
        + _fail("mkEl('saved-msg').textContent.indexOf('Error:') === 0")
        + _fail("mkEl('saved-msg').textContent.indexOf('loopback') >= 0")
        + _fail("mkEl('saved-msg').textContent !== 'Saved ✓'")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"
