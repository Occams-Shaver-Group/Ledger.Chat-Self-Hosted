"""The manual general-journal modal, executed under node.

The page functions are located by signature and run against a stub DOM and
``fetch``; the tests assert what the page actually sends (URL, pence, legs)
rather than grepping for strings.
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


_JOURNAL_FUNCTIONS = (
    "function journalPence(",
    "function journalTotals(",
    "function journalErrorMessage(",
    "function journalIdempotencyKey(",
    "async function submitJournal(",
)

_PAGE_STUBS = """
const calls = [];
const dom = {};
function mkEl(id) {
  if (!dom[id]) {
    var el = {
      id: id, style: {}, innerHTML: '', textContent: '', className: '',
      value: '', disabled: false, options: [], __open: false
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
  querySelectorAll: function(){ return []; },
  createElement: function(){ return mkEl('__created__'); }
};
var window = { crypto: null };
var JournalState = { lines: [], accounts: null, draftId: null };
function closeJournalNew(){ mkEl('journal-overlay').classList.remove('open'); }
function entityParam(){ return ''; }
function esc(v){ return String(v == null ? '' : v); }
function fmtMoney(v){ return String(v); }
function apiErrorMessage(data, status) {
  if (data) {
    var d = data.detail || data.message;
    if (typeof d === 'string') return d;
    if (d && typeof d === 'object') return d.message || d.type || JSON.stringify(d);
    if (d) return String(d);
  }
  return 'HTTP ' + status;
}
"""


def _journal_source(html: str, *extra: str) -> str:
    names = _JOURNAL_FUNCTIONS + tuple(extra)
    return "\n".join(_function_source(html, signature) for signature in names)


def _fail(message: str) -> str:
    return f"if (!({message})) throw new Error({json.dumps(message)});\n"


# ---------------------------------------------------------------------------
# Amounts are pounds on screen, integer pence on the wire
# ---------------------------------------------------------------------------


def test_journal_converts_pounds_to_integer_pence() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _journal_source(html)
    body = (
        _PAGE_STUBS
        + source
        + "\n"
        + _fail("journalPence('85.50') === 8550")
        + _fail("journalPence('1,234.56') === 123456")
        + _fail("journalPence('0.01') === 1")
        + _fail("journalPence('') === 0")
        + _fail("journalPence('abc') === 0")
        + _fail("journalPence('-5') === 0")
        + "JournalState.lines = [\n"
        + "  { debit: '250', credit: '' },\n"
        + "  { debit: '', credit: '249.99' }\n"
        + "];\n"
        + _fail("journalTotals().debit === 25000")
        + _fail("journalTotals().credit === 24999")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Typing must not rebuild the list (that would steal focus each keystroke)
# ---------------------------------------------------------------------------


def test_typing_a_side_clears_the_other_without_rerendering() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function journalPence(",
            "function journalTotals(",
            "function journalUpdateBalance(",
            "function journalSetLine(",
        )
    )
    body = (
        _PAGE_STUBS
        + source
        + "\n"
        + "JournalState.lines = [{ account_id: 'acc-a', debit: '', credit: '100', description: '' }];\n"
        + "mkEl('journal-lines').innerHTML = 'rendered';\n"
        + "journalSetLine(0, 'debit', '250');\n"
        + _fail("JournalState.lines[0].debit === '250'")
        + _fail("JournalState.lines[0].credit === ''")
        + _fail("mkEl('journal-lines').innerHTML === 'rendered'")
        + _fail("mkEl('journal-balance').textContent.indexOf('not balanced') >= 0")
        + "journalSetLine(0, 'credit', '250');\n"
        + _fail("JournalState.lines[0].debit === ''")
        + _fail("JournalState.lines[0].credit === '250'")
        + _fail("mkEl('journal-balance').textContent.indexOf('balanced') >= 0")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Unbalanced entries never reach the API
# ---------------------------------------------------------------------------


def test_unbalanced_journal_is_refused_before_any_request() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _journal_source(html)
    body = (
        _PAGE_STUBS
        + "function fetch(){ calls.push('fetch'); throw new Error('must not fetch'); }\n"
        + source
        + "\n"
        + "JournalState.lines = [\n"
        + "  { account_id: 'acc-a', debit: '100', credit: '', description: '' },\n"
        + "  { account_id: 'acc-b', debit: '', credit: '90', description: '' }\n"
        + "];\n"
        + "mkEl('journal-description').value = 'Owner capital';\n"
        + "mkEl('journal-date').value = '2026-02-01';\n"
        + "submitJournal(true).then(function(){\n"
        + _fail("calls.length === 0")
        + _fail("mkEl('journal-error').textContent.indexOf('equal') >= 0")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Save draft then post: the balanced legs the API receives
# ---------------------------------------------------------------------------


def test_journal_creates_a_draft_then_posts_it() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _journal_source(html)
    body = (
        _PAGE_STUBS
        + """
function fetch(url, opts) {
  calls.push({ url: url, opts: opts || {} });
  if (calls.length === 1) {
    return Promise.resolve({ ok: true, status: 201, json: function(){
      return Promise.resolve({ id: 'tx-1' }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function(){
    return Promise.resolve({ status: 'posted' }); } });
}
"""
        + source
        + "\n"
        + "JournalState.lines = [\n"
        + "  { account_id: 'acc-bank', debit: '2500', credit: '', description: 'Cash in' },\n"
        + "  { account_id: 'acc-capital', debit: '', credit: '2500', description: '' }\n"
        + "];\n"
        + "mkEl('journal-description').value = 'Owner capital introduced';\n"
        + "mkEl('journal-date').value = '2026-02-01';\n"
        + "submitJournal(true).then(function(){\n"
        + _fail("calls.length === 2")
        + _fail("calls[0].url === '/api/transactions'")
        + _fail("calls[0].opts.method === 'POST'")
        + "  var sent = JSON.parse(calls[0].opts.body);\n"
        + _fail("sent.description === 'Owner capital introduced'")
        + _fail("sent.effective_date === '2026-02-01'")
        + _fail("sent.postings.length === 2")
        + _fail("sent.postings[0].account_id === 'acc-bank'")
        + _fail("sent.postings[0].debit_amount === 250000")
        + _fail("sent.postings[0].credit_amount === 0")
        + _fail("sent.postings[1].credit_amount === 250000")
        + _fail("/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(sent.idempotency_key)")
        + _fail("calls[1].url === '/api/transactions/tx-1/post'")
        + _fail("calls[1].opts.method === 'POST'")
        + _fail("mkEl('journal-overlay').__open === false")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# A refused post keeps the saved draft and retries only the post
# ---------------------------------------------------------------------------


def test_refused_post_keeps_the_draft_and_retry_does_not_recreate_it() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _journal_source(html)
    body = (
        _PAGE_STUBS
        + """
function fetch(url, opts) {
  calls.push({ url: url, opts: opts || {} });
  if (calls.length === 1) {
    return Promise.resolve({ ok: true, status: 201, json: function(){
      return Promise.resolve({ id: 'tx-7' }); } });
  }
  if (calls.length === 2) {
    return Promise.resolve({ ok: false, status: 409, json: function(){
      return Promise.resolve({ detail: {
        type: 'approval_required',
        message: 'This entry needs a second approval before it can post.'
      } }); } });
  }
  return Promise.resolve({ ok: true, status: 200, json: function(){
    return Promise.resolve({ status: 'posted' }); } });
}
"""
        + source
        + "\n"
        + "JournalState.lines = [\n"
        + "  { account_id: 'acc-a', debit: '1000', credit: '', description: '' },\n"
        + "  { account_id: 'acc-b', debit: '', credit: '1000', description: '' }\n"
        + "];\n"
        + "mkEl('journal-description').value = 'Large entry';\n"
        + "mkEl('journal-date').value = '2026-02-02';\n"
        + "mkEl('journal-overlay').classList.add('open');\n"
        + "submitJournal(true).then(function(){\n"
        + _fail("calls.length === 2")
        + _fail("JournalState.draftId === 'tx-7'")
        + _fail("mkEl('journal-overlay').__open === true")
        + _fail("mkEl('journal-error').textContent === 'This entry needs a second approval before it can post.'")
        + _fail("mkEl('journal-status').textContent.indexOf('tx-7') >= 0")
        + _fail("mkEl('journal-save').disabled === false")
        + "  calls.length = 0;\n"
        + "  return submitJournal(true);\n"
        + "}).then(function(){\n"
        + _fail("calls.length === 1")
        + _fail("calls[0].url === '/api/transactions/tx-7/post'")
        + _fail("mkEl('journal-overlay').__open === false")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Save draft (no post) closes without calling the post route
# ---------------------------------------------------------------------------


def test_save_draft_does_not_post() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _journal_source(html)
    body = (
        _PAGE_STUBS
        + """
function fetch(url, opts) {
  calls.push({ url: url, opts: opts || {} });
  return Promise.resolve({ ok: true, status: 201, json: function(){
    return Promise.resolve({ transaction: { id: 'tx-draft' } }); } });
}
"""
        + source
        + "\n"
        + "JournalState.lines = [\n"
        + "  { account_id: 'acc-a', debit: '500', credit: '', description: '' },\n"
        + "  { account_id: 'acc-b', debit: '', credit: '500', description: '' }\n"
        + "];\n"
        + "mkEl('journal-description').value = 'Draft entry';\n"
        + "mkEl('journal-date').value = '2026-02-03';\n"
        + "submitJournal(false).then(function(){\n"
        + _fail("calls.length === 1")
        + _fail("calls[0].url === '/api/transactions'")
        + _fail("JournalState.draftId === 'tx-draft'")
        + _fail("mkEl('journal-overlay').__open === false")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"
