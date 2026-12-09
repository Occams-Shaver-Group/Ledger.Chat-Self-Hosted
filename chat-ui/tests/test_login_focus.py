"""The login overlay's open transition, executed under node.

The session poll asks /api/session every 15 seconds. While the login form is
up that answer is always 401, so showLogin is called again and again. Only the
closed -> open transition may move focus, drop the cookie or reset the error;
a repeat must leave a person mid-password exactly where they are.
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


_STUBS = """
const calls = { fetch: 0, focus: 0, sandbox: 0, timeouts: [] };
function mkEl(id) {
  var el = {
    id: id, textContent: '', style: {}, __open: false, __children: [],
    classList: {
      contains: function(c){ return c === 'open' && el.__open; },
      add: function(c){ if (c === 'open') el.__open = true; },
      remove: function(c){ if (c === 'open') el.__open = false; }
    },
    contains: function(node){ return node === el || el.__children.indexOf(node) >= 0; },
    focus: function(){ calls.focus += 1; activeElement = el; }
  };
  return el;
}
var overlay = mkEl('login-overlay');
var err = mkEl('login-error');
var email = mkEl('login-email');
var password = mkEl('login-password');
overlay.__children = [err, email, password];
var elements = {
  'login-overlay': overlay, 'login-error': err, 'login-email': email,
  'login-password': password
};
var activeElement = null;
var document = {
  getElementById: function(id){ return elements[id] || null; },
  get activeElement(){ return activeElement; }
};
var window = { __AA_SANDBOX__: false };
function showSandboxExpired(){ calls.sandbox += 1; }
function fetch(){ calls.fetch += 1; return Promise.resolve({}); }
function setTimeout(fn, ms){ calls.timeouts.push(fn); return calls.timeouts.length; }
function runTimers(){ while (calls.timeouts.length) calls.timeouts.shift()(); }
"""


def _source(html: str) -> str:
    return _function_source(html, "function showLogin(")


def _fail(message: str) -> str:
    return f"if (!({message})) throw new Error({json.dumps(message)});\n"


# ---------------------------------------------------------------------------
# A repeat call is a no-op for focus, logout and the error line
# ---------------------------------------------------------------------------


def test_reopening_an_already_open_login_keeps_the_password_focus() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _STUBS
        + _source(html)
        + "\n"
        # First open: focus is moved to the email field.
        + "showLogin(false);\n"
        + _fail("overlay.__open === true")
        + _fail("calls.fetch === 1")
        + _fail("calls.timeouts.length === 1")
        + "runTimers();\n"
        + _fail("calls.focus === 1 && activeElement === email")
        # The person moves to the password field and a failed attempt shows.
        + "activeElement = password;\n"
        + "err.textContent = 'Wrong email or password.'; err.style.display = 'block';\n"
        # The 15s poll calls showLogin again with the same dead session.
        + "showLogin(false);\n"
        + _fail("calls.fetch === 1")            # no second logout
        + _fail("calls.timeouts.length === 0")  # no second focus timer
        + _fail("calls.focus === 1")            # focus was not stolen
        + _fail("activeElement === password")
        + _fail("err.textContent === 'Wrong email or password.'")
        + _fail("err.style.display === 'block'")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# The deferred focus must not steal a caret that arrived during the timer
# ---------------------------------------------------------------------------


def test_the_fifty_millisecond_focus_does_not_steal_a_click_in_the_form() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _STUBS
        + _source(html)
        + "\n"
        + "showLogin(false);\n"
        + "activeElement = password;\n"
        + "runTimers();\n"
        + _fail("calls.focus === 0")
        + _fail("activeElement === password")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# The first open still does its job
# ---------------------------------------------------------------------------


def test_the_first_open_focuses_the_email_and_shows_the_expiry_notice() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _STUBS
        + _source(html)
        + "\n"
        + "showLogin(true);\n"
        + _fail("overlay.__open === true")
        + _fail("calls.fetch === 1")
        + _fail("err.textContent.indexOf('session expired') >= 0")
        + _fail("err.style.display === 'block'")
        + "runTimers();\n"
        + _fail("calls.focus === 1 && activeElement === email")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Sandbox mode never opens the password door
# ---------------------------------------------------------------------------


def test_sandbox_mode_still_diverts_to_the_expired_panel() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _STUBS
        + _source(html)
        + "\n"
        + "window.__AA_SANDBOX__ = true;\n"
        + "showLogin(false);\n"
        + _fail("calls.sandbox === 1")
        + _fail("overlay.__open === false")
        + _fail("calls.fetch === 0")
        + _fail("calls.timeouts.length === 0")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"
