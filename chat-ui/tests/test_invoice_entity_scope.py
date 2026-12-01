"""Issue #5 — the Invoices panel belongs to the SELECTED company.

The reported defect: after forming a second company (US, USD, Florida) the
workspace reset to zero, but the Invoices panel still showed the UK
company's GBP invoices.  Two causes:

* ``switchEntity`` reloaded the contacts, reports, books and pending drafts
  under the new company — but never the invoice panel, and never cleared the
  card/list it was showing.  The previous company's invoices simply stayed
  on screen.
* The request carried no company at all: ``loadInvoices`` asked for
  ``/api/invoices?limit=50`` and the API accepted no ``entity_id``, so even a
  refetch returned every company's invoices.

These tests execute the page's own functions under node, the page-function
pattern ``test_currency_fmt.py`` uses: a stub DOM/fetch records what the
page actually does.  Functions are located by name; their bodies are
asserted by EXECUTION, never by string matching.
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
    """The node binary, including an nvm install that is not on PATH."""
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
    """Return one top-level function's full source, braces balanced."""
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


#: The page's names that the executed functions read but this test stubs.
_PAGE_STUBS = """
const calls = [];
const dom = {};
function mkEl(id) {
  if (!dom[id]) dom[id] = {
    id: id, style: {}, innerHTML: '', textContent: '', className: '',
    value: '', disabled: false, options: [],
    classList: {
      contains: function(){ return false; },
      add: function(){}, remove: function(){}
    }
  };
  return dom[id];
}
var document = {
  getElementById: mkEl,
  querySelectorAll: function(){ return []; },
  createElement: function(){ return mkEl('__created__'); }
};
var AppState = { entityId: 'uk-entity' };
var isProcessing = false;
function loadChatScope(){}
var contactCache = {};
var OrchState = { transactionId: null };
var InvoiceState = {
  previewInvoiceId: null, cardInvoiceId: null, cardStatus: null,
  transactionStatus: null, approvalId: null
};
var InvoiceFilter = { preset: 'all', from: '', to: '' };
var INVOICE_FILTER_KEY = 'aa.invoices.filter';
var invoicesGen = 0;
var _invoiceRevenueAccounts = null;
function setCurrencyFor(){ calls.push('currency'); }
function currentEntity(){ return { id: 'us-entity', name: 'US Widgets Inc' }; }
function syncEntitySelect(){}
function renderPreview(){ calls.push('preview'); }
function setPreviewStatus(){ calls.push('status'); }
function loadPendingDrafts(){ calls.push('pending'); }
function loadFormanceReport(){ calls.push('formance'); }
function loadBooks(){ calls.push('books'); }
function loadContacts(){ calls.push('contacts'); return Promise.resolve(); }
function clearEntryPreview(){ calls.push('preview-cleared'); }
function hideExtractedText(){}
function setProposedReference(){}
function renderCompanyDetails(){}
function markInvoiceListSelection(){}
function esc(v){ return String(v == null ? '' : v); }
function fmtMoney(v){ return String(v); }
function invoiceContactName(){ return ''; }
function invoiceCustomerName(inv){ return inv.contact_name || ''; }
function invoiceStatusLabel(inv){ return inv.status || 'draft'; }
"""


def _fail(message: str) -> str:
    return f"if (!({message})) throw new Error({json.dumps(message)});\n"


# ---------------------------------------------------------------------------
# The visible symptom: switching company leaves the old invoices on screen
# ---------------------------------------------------------------------------


def test_switching_company_clears_the_previous_invoices_and_reloads() -> None:
    """The rows, the card and the cache of the old company must not survive.

    This is the report: after the company changed, the Invoices panel kept
    showing the previous company's GBP invoices.  A switch must clear the
    list and the card at once and ask for the new company's book.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function renderInvoiceCount(",
            "function resetInvoiceScope(",
            "function switchEntity(",
        )
    )
    body = (
        _PAGE_STUBS
        + "function loadInvoices(){ calls.push('invoices'); }\n"
        + source
        + "\n"
        + "var invoiceCache = [];\n"
        + "invoiceCache = [{ id: 'uk-inv', reference: 'INV-2025-0001', total: 120000 }];\n"
        + "InvoiceState.cardInvoiceId = 'uk-inv';\n"
        + "mkEl('invoices-list').innerHTML = "
        + "'<div class=\"invoice-item\">INV-2025-0001</div>';\n"
        + "mkEl('invoice-card').style.display = 'flex';\n"
        + "switchEntity('us-entity');\n"
        + _fail("AppState.entityId === 'us-entity'")
        + _fail("invoiceCache.length === 0")
        + _fail("InvoiceState.cardInvoiceId === null")
        + _fail("mkEl('invoice-card').style.display === 'none'")
        + _fail("mkEl('invoices-list').innerHTML.indexOf('INV-2025-0001') === -1")
        + _fail("calls.indexOf('invoices') >= 0")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# Even a refetch must ask for the selected company
# ---------------------------------------------------------------------------


def test_the_invoice_list_is_fetched_for_the_selected_company() -> None:
    """``loadInvoices`` sends ``entity_id`` — the API scopes on it."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function isoDay(",
            "function invoiceRangeFor(",
            "function invoiceFilterQuery(",
            "function renderInvoiceCount(",
            "async function loadInvoices(",
        )
    )
    body = (
        _PAGE_STUBS
        + "var lastUrl = null;\n"
        + "var invoiceCache = [];\n"
        + "function fetch(url) {\n"
        + "  lastUrl = url;\n"
        + "  return Promise.resolve({ ok: true, json: function(){\n"
        + "    return Promise.resolve({ invoices: [], total: 0 }); } });\n"
        + "}\n"
        + source
        + "\n"
        + "AppState.entityId = 'us-entity';\n"
        + "loadInvoices().then(function(){\n"
        + _fail("lastUrl.indexOf('entity_id=us-entity') >= 0")
        + _fail("lastUrl.indexOf('limit=50') >= 0")
        + "  AppState.entityId = null;\n"
        + "  return loadInvoices();\n"
        + "}).then(function(){\n"
        + _fail("lastUrl.indexOf('entity_id=') === -1")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# A reply for a company the user has already left must not repaint the panel
# ---------------------------------------------------------------------------


def test_a_stale_list_reply_cannot_repaint_the_wrong_company() -> None:
    """The slow UK reply must not land after the switch to the US company."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function isoDay(",
            "function invoiceRangeFor(",
            "function invoiceFilterQuery(",
            "function renderInvoiceCount(",
            "async function loadInvoices(",
            "function resetInvoiceScope(",
        )
    )
    body = (
        _PAGE_STUBS
        + "var invoiceCache = [];\n"
        + "var resolveFetch = null;\n"
        + "function fetch(url) {\n"
        + "  return new Promise(function(resolve){ resolveFetch = resolve; });\n"
        + "}\n"
        + source
        + "\n"
        + "var pending = loadInvoices();\n"
        + "resetInvoiceScope();\n"
        + "resolveFetch({ ok: true, json: function(){ return Promise.resolve({\n"
        + "  invoices: [{ id: 'uk-inv', reference: 'INV-2025-0001', total: 120000,\n"
        + "              issue_date: '2025-01-01', due_date: '2025-02-01', status: 'draft' }],\n"
        + "  total: 1 }); } });\n"
        + "pending.then(function(){\n"
        + _fail("invoiceCache.length === 0")
        + _fail("mkEl('invoices-list').innerHTML.indexOf('INV-2025-0001') === -1")
        + "  console.log('ok');\n"
        + "}).catch(function(e){ console.error(e.message); process.exit(1); });\n"
    )
    assert _run(body) == "ok"
