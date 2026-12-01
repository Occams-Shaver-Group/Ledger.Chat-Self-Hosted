"""Issue #17 — the Company Details page and the invoice speak the region's tax.

The reporter's company is US (``sales_tax`` / ``us-gaap`` / USD), yet the
Company Details form labelled its tax fields ``VAT scheme`` / ``VAT number`` /
``VAT registered``, the Company tab showed those rows, the invoice composer
totalled a ``VAT`` column, and the rendered PDF printed ``VAT Rate`` / ``VAT``.
The word is not a constant: a UK/EU book says VAT, a US book says Sales tax.

These tests execute the page's own functions under node (the page-function
pattern ``test_invoice_entity_scope.py`` uses) and assert the rendered text,
so a label that is merely renamed in the markup but never populated fails.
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

#: The words the API derives (GET /entities → tax_labels / identity_labels).
US_TAX = {
    "tax": "Sales tax",
    "rate": "Sales tax rate",
    "number": "Sales tax permit",
    "scheme": "Sales tax scheme",
    "registered": "Sales tax registered",
    "registration": "Sales tax registration",
}
GB_TAX = {
    "tax": "VAT",
    "rate": "VAT rate",
    "number": "VAT number",
    "scheme": "VAT scheme",
    "registered": "VAT registered",
    "registration": "VAT registration",
}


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


def _stubs() -> str:
    """The page names the executed functions read, stubbed for node."""
    return """
const dom = {};
function mkEl(id) {
  if (!dom[id]) dom[id] = {
    id: id, style: {}, innerHTML: '', textContent: '', className: '',
    value: '', disabled: false, options: [],
    querySelectorAll: function(){ return []; },
    querySelector: function(){ return null; },
    classList: { contains: function(){ return false; }, add: function(){}, remove: function(){} }
  };
  return dom[id];
}
var document = { getElementById: mkEl };
var CURRENT_ENTITY = null;
function currentEntity(){ return CURRENT_ENTITY; }
var taxRegistrationsCache = {};
function esc(v){ return String(v == null ? '' : v); }
function fmtMoney(pence){ return String(pence); }
function readInvoiceLines(){ return []; }
function invoiceVatBp(label){ return 0; }
function invoiceVatOn(net, bp){ return 0; }
function invoiceRegistrationBp(id){ return 0; }
"""


def _fail(message: str) -> str:
    return f"if (!({message})) throw new Error({json.dumps(message)});\n"


def _tax_block() -> str:
    """The page source from CURRENCY through the formatter and labels."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    start = html.index("var CURRENCY = {")
    end = html.index("var _apiEntitiesCache = null;")
    return html[start:end]


# ---------------------------------------------------------------------------
# The word follows the company
# ---------------------------------------------------------------------------


def test_the_tax_word_comes_from_the_entity_response() -> None:
    body = (
        _stubs()
        + _tax_block()
        + "CURRENT_ENTITY = { tax_labels: "
        + json.dumps(US_TAX)
        + ", tax_system: 'sales_tax' };\n"
        + _fail("taxLabelsFor(CURRENT_ENTITY).tax === 'Sales tax'")
        + "CURRENT_ENTITY = { tax_labels: "
        + json.dumps(GB_TAX)
        + ", tax_system: 'vat' };\n"
        + _fail("taxLabelsFor(CURRENT_ENTITY).tax === 'VAT'")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_a_legacy_api_keeps_the_legacy_vat_wording() -> None:
    """An entity without the new labels must not lose its tax language."""
    body = (
        _stubs()
        + _tax_block()
        + "CURRENT_ENTITY = { tax_system: 'sales_tax' };\n"
        + _fail("taxLabelsFor(CURRENT_ENTITY).tax === 'VAT'")
        + _fail("taxLabelsFor(null).number === 'VAT number'")
        + _fail("identityLabelsFor(CURRENT_ENTITY).number === 'Company number'")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


# ---------------------------------------------------------------------------
# The Company Details page (view + edit form)
# ---------------------------------------------------------------------------


def test_the_company_tab_names_a_us_companys_tax_sales_tax() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function taxLabelsFor(",
            "function identityLabelsFor(",
            "function taxRegistrationSummary(",
            "function companyDetailRows(",
        )
    )
    entity = {
        "id": "us-1",
        "name": "Trumpland",
        "address_line1": "1 Main Street",
        "address_line2": None,
        "city": "Columbus",
        "postcode": "OH 43215",
        "country": "United States",
        "company_number": "12-3456789",
        "email": None,
        "phone": None,
        "legal_type": "llc",
        "framework": "us-gaap",
        "fiscal_year_start": "01-01",
        "vat_registered": False,
        "vat_number": None,
        "vat_scheme": None,
        "tax_system": "sales_tax",
        "jurisdiction": "US",
        "tax_labels": US_TAX,
        "identity_labels": {"number": "EIN", "tax": "Sales tax permit"},
    }
    body = (
        _stubs()
        + "taxRegistrationsCache['us-1'] = "
        + json.dumps(
            [{"state": "OH", "label": "Ohio (state + local, blended)", "rate_bp": 725}]
        )
        + ";\n"
        + source
        + "\nvar out = companyDetailRows("
        + json.dumps(entity)
        + ");\n"
        + _fail("out.indexOf('Sales tax registration') >= 0")
        + _fail("out.indexOf('OH (7.25%)') >= 0")
        + _fail("out.indexOf('EIN') >= 0")
        # No UK word or UK registration label survives in a US company's details.
        + _fail("out.indexOf('VAT') === -1")
        + _fail("out.indexOf('Company No') === -1")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_the_company_tab_still_says_vat_for_a_gb_company() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function taxLabelsFor(",
            "function identityLabelsFor(",
            "function taxRegistrationSummary(",
            "function companyDetailRows(",
        )
    )
    entity = {
        "id": "gb-1",
        "name": "Acme Ltd",
        "address_line1": "1 High Street",
        "address_line2": None,
        "city": "London",
        "postcode": "E1 1AA",
        "country": "United Kingdom",
        "company_number": "01234567",
        "email": None,
        "phone": None,
        "legal_type": "limited_company",
        "framework": "uk-gaap",
        "fiscal_year_start": "04-06",
        "vat_registered": True,
        "vat_number": "GB123456789",
        "vat_scheme": "standard",
        "tax_system": "vat",
        "jurisdiction": "GB",
        "tax_labels": GB_TAX,
        "identity_labels": {"number": "Company No", "tax": "VAT"},
    }
    body = (
        _stubs()
        + source
        + "\nvar out = companyDetailRows("
        + json.dumps(entity)
        + ");\n"
        + _fail("out.indexOf('VAT registered') >= 0")
        + _fail("out.indexOf('VAT number') >= 0")
        + _fail("out.indexOf('VAT scheme') >= 0")
        + _fail("out.indexOf('Company No') >= 0")
        + _fail("out.indexOf('Sales tax') === -1")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_the_edit_form_is_relabelled_and_hides_the_vat_scheme_for_the_us() -> None:
    """`standard / cash / flat_rate` are UK VAT schemes, not a US field."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function setLabelText(",
            "function taxLabelsFor(",
            "function identityLabelsFor(",
            "function applyCompanyTaxLabels(",
        )
    )
    us = {"tax_system": "sales_tax", "tax_labels": US_TAX,
          "identity_labels": {"number": "EIN", "tax": "Sales tax permit"}}
    gb = {"tax_system": "vat", "tax_labels": GB_TAX,
          "identity_labels": {"number": "Company No", "tax": "VAT"}}
    body = (
        _stubs()
        + source
        + "\napplyCompanyTaxLabels(" + json.dumps(us) + ", null);\n"
        + _fail("mkEl('co-vat-scheme-label').textContent === 'Sales tax scheme'")
        + _fail("mkEl('co-vat-registered-label').textContent === 'Sales tax registered'")
        + _fail("mkEl('co-vat-number-label').textContent === 'Sales tax permit'")
        + _fail("mkEl('co-company-number-label').textContent === 'EIN'")
        + _fail("mkEl('co-vat-scheme-row').style.display === 'none'")
        + "applyCompanyTaxLabels(" + json.dumps(gb) + ", null);\n"
        + _fail("mkEl('co-vat-number-label').textContent === 'VAT number'")
        + _fail("mkEl('co-company-number-label').textContent === 'Company No'")
        + _fail("mkEl('co-vat-scheme-row').style.display !== 'none'")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_the_company_details_markup_has_no_static_tax_labels() -> None:
    """The labels must be populated from the region, not baked into the form."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    modal = html.split(
        '<div class="admin-form" id="company-details-edit"', 1
    )[1].split('<div class="modal-btn-row" id="company-view-actions"', 1)[0]

    for element_id in (
        "co-vat-scheme-label",
        "co-vat-registered-label",
        "co-vat-number-label",
        "co-company-number-label",
    ):
        assert 'id="' + element_id + '"' in modal, element_id
    assert "<label>VAT scheme</label>" not in modal
    assert "VAT registered</label>" not in modal

    fill = html.split("function fillCompanyEditFrom", 1)[1].split("\n}", 1)[0]
    assert "applyCompanyTaxLabels(e, profile)" in fill


# ---------------------------------------------------------------------------
# The invoice composer and the printed document's totals
# ---------------------------------------------------------------------------


def test_the_invoice_totals_use_the_entitys_tax_word() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = "\n".join(
        _function_source(html, signature)
        for signature in (
            "function recalcInvoiceTotals(",
        )
    )
    body = (
        _stubs()
        + _tax_block()
        + source
        + "\nCURRENT_ENTITY = { tax_labels: " + json.dumps(US_TAX) + " };\n"
        + "recalcInvoiceTotals();\n"
        + _fail("mkEl('invoice-totals').innerHTML.indexOf('Sales tax') >= 0")
        + _fail("mkEl('invoice-totals').innerHTML.indexOf('VAT') === -1")
        + "\nCURRENT_ENTITY = { tax_labels: " + json.dumps(GB_TAX) + " };\n"
        + "recalcInvoiceTotals();\n"
        + _fail("mkEl('invoice-totals').innerHTML.indexOf('VAT') >= 0")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_the_invoice_line_hint_and_preview_use_the_tax_word() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    line = _function_source(html, "function addInvoiceLine(")
    preview = _function_source(html, "function renderInvoicePreview(")

    # Neither the line hint nor the preview totals may hard-code the word.
    assert ">VAT <span class=\"inv-line-vat-amt\">" not in line
    assert "tax.tax" in line
    assert "'<span>VAT <strong>'" not in preview
    assert "taxLabelsFor(currentEntity())" in preview


def test_the_invoice_lines_label_follows_the_tax_word() -> None:
    """`description · qty · unit price · VAT` is rewritten with the company."""
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    block = _tax_block()
    body = (
        _stubs()
        + block
        + "\nCURRENT_ENTITY = { tax_labels: " + json.dumps(US_TAX) + " };\n"
        + "setCurrencyFor(CURRENT_ENTITY);\n"
        + _fail("mkEl('invoice-lines-label').textContent.indexOf('Sales tax') >= 0")
        + _fail("mkEl('invoice-lines-label').textContent.indexOf('VAT') === -1")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"


def test_the_add_company_form_labels_the_tax_block_from_the_profile() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    apply = _function_source(html, "window.applyJurisdiction = function()")

    assert "profile.tax_labels" in apply
    for element_id in (
        "add-company-vat-scheme-label",
        "add-company-vat-number-label",
        "add-company-vat-registered-label",
    ):
        assert element_id in apply, element_id
        assert 'id="' + element_id + '"' in html, element_id


def test_the_account_modal_names_the_entitys_tax_rate() -> None:
    """The chart's per-account default rate is a tax field too.

    A US book has no account-level VAT rate — the line's jurisdiction sets
    it — so the control is hidden there rather than left saying VAT.
    """
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    body = (
        _stubs()
        + _tax_block()
        + _function_source(html, "function openCoaAdd(")
        + "\nCURRENT_ENTITY = { tax_labels: " + json.dumps(US_TAX)
        + ", tax_system: 'sales_tax' };\n"
        + "openCoaAdd();\n"
        + _fail("mkEl('coa-add-vat-label').textContent === 'Sales tax rate (optional)'")
        + _fail("mkEl('coa-add-vat-row').style.display === 'none'")
        + "\nCURRENT_ENTITY = { tax_labels: " + json.dumps(GB_TAX)
        + ", tax_system: 'vat' };\n"
        + "openCoaAdd();\n"
        + _fail("mkEl('coa-add-vat-label').textContent === 'VAT rate (optional)'")
        + _fail("mkEl('coa-add-vat-row').style.display !== 'none'")
        + "console.log('ok');\n"
    )
    assert _run(body) == "ok"
