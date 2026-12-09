"""Aged AR/AP drill-down: bucket list -> item -> invoice or bill journal."""

from __future__ import annotations

import glob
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


def test_the_aging_rows_and_buckets_are_clickable() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert 'onclick="openAgedItem(' in html
    assert 'class="aged-row"' in html
    assert 'onclick="openAgedBucket(' in html
    assert 'class="report-bucket-row"' in html
    assert 'id="aging-overlay"' in html
    assert "async function openInvoiceFromAging(" in html
    assert "fetch('/api/transactions/' + encodeURIComponent(item.transaction_id)" in html
    assert "fetch('/api/invoices/' + encodeURIComponent(invoiceId)" in html


def test_aging_bucket_boundaries_match_the_engine() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _function_source(html, "function agingBucketFor(")
    out = _run(
        f"{source}\nconsole.log([0,30,31,60,61,90,91,400].map(agingBucketFor).join(','));"
    )
    assert out == "0-30,0-30,31-60,31-60,61-90,61-90,90+,90+"


def test_a_bucket_opens_only_its_own_outstanding_items() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _function_source(html, "function agingBucketFor(") + "\n" + _function_source(
        html, "function openAgedBucket("
    )
    stubs = """
var currentFormanceReport = {report_type: 'aged-receivables', report: {items: [
  {ref: 'INV-1', days_overdue: 10, outstanding_pence: 100, date: '2026-01-01'},
  {ref: 'INV-2', days_overdue: 45, outstanding_pence: 200, date: '2026-01-02'},
  {ref: 'INV-3', days_overdue: 95, outstanding_pence: 300, date: '2026-01-03'},
  {ref: 'INV-4', days_overdue: 45, outstanding_pence: 0, date: '2026-01-04'}
]}};
function agingItems() { return currentFormanceReport.report.items; }
function agingReportType() { return currentFormanceReport.report_type; }
function agingReportTitle() { return 'Aged Receivables'; }
function esc(value) { return String(value == null ? '' : value); }
function fmtMoney(value) { return String(value); }
function agingItemRow(item, index) { return 'ROW:' + item.ref + ':' + index; }
var shown = '';
function openAgingDrilldown(title, body) { shown = title + '|' + body; }
"""
    out = _run(f"{stubs}\n{source}\nopenAgedBucket('31-60');\nconsole.log(shown);")
    assert "31-60" in out
    assert "ROW:INV-2:1" in out
    assert "INV-1" not in out
    assert "INV-3" not in out
    assert "INV-4" not in out


def test_ar_routes_to_invoice_card_and_ap_to_detail_modal() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _function_source(html, "async function openAgedItem(")
    stubs = """
var currentFormanceReport = {report_type: 'aged-receivables', report: {items: [
  {ref: 'INV-1', invoice_id: 'inv-1'}
]}};
function agingItems() { return currentFormanceReport.report.items; }
function agingReportType() { return currentFormanceReport.report_type; }
var calls = [];
async function openInvoiceFromAging(id) { calls.push('invoice:' + id); }
async function openAgedItemDetail(item) { calls.push('detail:' + item.ref); }
"""
    out = _run(
        f"{stubs}\n{source}\n"
        "(async () => { await openAgedItem(0);"
        " currentFormanceReport.report_type = 'aged-payables';"
        " await openAgedItem(0); console.log(calls.join(',')); })();"
    )
    assert out == "invoice:inv-1,detail:INV-1"


def test_aging_summary_escapes_hostile_text() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    esc_source = _function_source(html, "function esc(")
    summary_source = _function_source(html, "function agingSummaryHtml(")
    stubs = """
var currentFormanceReport = {report_type: 'aged-payables', report: {}};
function agingReportType() { return currentFormanceReport.report_type; }
function agingBucketFor() { return '0-30'; }
function fmtMoney(value) { return String(value); }
"""
    out = _run(
        f"{stubs}\n{esc_source}\n{summary_source}\n"
        "console.log(agingSummaryHtml({ref: '<img src=x onerror=alert(1)>',"
        " contact_name: '<script>alert(1)</script>', date: '2026-01-01',"
        " days_overdue: 1, original_pence: 100, paid_pence: 0,"
        " outstanding_pence: 100}));"
    )
    assert "&lt;img" in out
    assert "&lt;script&gt;" in out
    assert "<img" not in out
    assert "<script>" not in out
