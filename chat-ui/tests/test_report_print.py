"""The Print button on the Formance reports pane.

D5 gave the API PDF/CSV/HTML output, but the visible reports pane is a
different, Formance-backed view. This is the user-facing print path: a
print-only header, a button that calls the browser's print dialog (where
"Save as PDF" lives), and a stylesheet that hides the rest of the app.
"""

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


def test_the_reports_pane_has_a_print_button_and_header() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert 'id="report-print"' in html
    assert 'onclick="printReport()"' in html
    assert 'id="report-print-title"' in html
    assert 'id="report-print-meta"' in html
    # Disabled until a report with a table has been rendered.
    assert 'disabled title="Print the report, or save it as a PDF"' in html


def test_print_css_isolates_the_report_and_hides_the_app() -> None:
    html = CHATUI_INDEX.read_text(encoding="utf-8")

    assert "@media print" in html
    assert ".topbar, .sandbox-banner, .modal-overlay," in html
    assert ".books-pane, .chat-panel, .orch-pane { display:none !important; }" in html
    assert ".reports-pane > .pane-header, .report-controls, .report-actions," in html
    assert ".reports-pane.pane-collapsed > .collapse-target" in html
    assert ".report-print-head {" in html
    assert "display:block !important" in html
    assert "@page { size:A4 portrait; margin:14mm; }" in html


_PRINT_STUBS = """
var calls = 0;
var els = {
  'report-output': { querySelector: function(){ return HAS_TABLE ? {} : null; } },
  'report-print': { disabled: DISABLED }
};
function updateReportPrintHeader() {}
var document = { getElementById: function(id){ return els[id] || null; } };
var window = { print: function(){ calls++; } };
"""


def _print_runs(*, has_table: bool, disabled: bool) -> int:
    html = CHATUI_INDEX.read_text(encoding="utf-8")
    source = _function_source(html, "function printReport()")
    stubs = _PRINT_STUBS.replace("HAS_TABLE", "true" if has_table else "false")
    stubs = stubs.replace("DISABLED", "true" if disabled else "false")
    out = _run(f"{stubs}\n{source}\nprintReport();\nconsole.log(calls);")
    return int(out)


def test_print_only_runs_for_a_rendered_enabled_report() -> None:
    assert _print_runs(has_table=True, disabled=False) == 1
    assert _print_runs(has_table=False, disabled=False) == 0
    assert _print_runs(has_table=True, disabled=True) == 0
