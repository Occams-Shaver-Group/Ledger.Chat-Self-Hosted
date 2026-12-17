"""Unit tests for the year-end accounts pack pure helpers."""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
import zipfile
from datetime import date, datetime, timezone
from types import SimpleNamespace

from openpyxl import load_workbook

from src.services.report_render import render_report_csv
from src.services.year_end_pack_service import (
    CLOSING_JOURNAL_EXCLUSION_NOTE,
    FILING_PERIOD_PDF_HEADING,
    NOT_STATUTORY_WARNING,
    PDF_FALLBACK_LABEL,
    PROVISIONAL_HEADING,
    balance_sheet_sheet_rows,
    build_manifest,
    build_readme,
    build_working_papers_xlsx,
    build_zip,
    ct_apportionment,
    filing_accounts_status,
    manifest_bytes,
    profit_and_loss_sheet_rows,
    render_closing_journal_html,
    render_filing_period_html,
    select_filing_period,
    sha256_hex,
    trial_balance_sheet_rows,
    _assemble_pl_dict,
    _minimal_pdf_bytes,
)

GENERATED_AT = datetime(2026, 4, 5, 9, 30, tzinfo=timezone.utc)


def _close(**overrides):
    data = {
        "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "entity_id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "fiscal_year_start": date(2025, 4, 1),
        "fiscal_year_end": date(2026, 3, 31),
        "pack_version": 1,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _entity(name: str = "Acme & Sons Ltd"):
    return SimpleNamespace(name=name)


def _filing_period(start: date, end: date, *, id_: uuid.UUID | None = None):
    return SimpleNamespace(
        id=id_ or uuid.uuid4(),
        regime="uk_ct",
        start_date=start,
        end_date=end,
        label=f"CT {start.isoformat()} to {end.isoformat()}",
    )


def _pence(text: str) -> int:
    negative = text.startswith("-")
    body = text.lstrip("-")
    whole, _, fraction = body.partition(".")
    value = int(whole or 0) * 100 + int((fraction + "00")[:2])
    return -value if negative else value


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_sha256_hex_known_digest() -> None:
    assert (
        sha256_hex(b"abc")
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )
    assert len(sha256_hex(b"")) == 64


def test_manifest_is_deterministic_and_hashes_match_bytes() -> None:
    files = {"b.csv": b"beta", "a.txt": b"alpha"}
    filing = {
        "regime": "uk_ct",
        "label": "CT period",
        "start_date": "2025-04-01",
        "end_date": "2026-03-31",
        "equal_to_accounting_year": True,
    }
    first = build_manifest(
        _close(), _entity(), files, filing, None, GENERATED_AT
    )
    second = build_manifest(
        _close(), _entity(), files, filing, None, GENERATED_AT
    )
    assert manifest_bytes(first) == manifest_bytes(second)
    assert json.loads(manifest_bytes(first)) == first

    assert first["close_id"] == "11111111-1111-1111-1111-111111111111"
    assert first["entity_id"] == "22222222-2222-2222-2222-222222222222"
    assert first["entity_name"] == "Acme & Sons Ltd"
    assert first["period"] == "year ending 2026-03-31"
    assert first["start_date"] == "2025-04-01"
    assert first["end_date"] == "2026-03-31"
    assert first["pack_version"] == 1
    assert first["superseded"] is False
    assert first["generated_at"] == "2026-04-05T09:30:00+00:00"
    assert first["filing_period"] == filing
    assert first["prior_close"] is None
    assert first["warning"] == NOT_STATUTORY_WARNING
    assert first["pl_exclusion_note"] == CLOSING_JOURNAL_EXCLUSION_NOTE
    assert first["source_revision"]
    assert first["optional_files_omitted"]
    assert [entry["filename"] for entry in first["files"]] == ["a.txt", "b.csv"]
    by_name = {entry["filename"]: entry for entry in first["files"]}
    for name, data in files.items():
        assert by_name[name]["bytes"] == len(data)
        assert by_name[name]["sha256"] == sha256_hex(data)
        assert by_name[name]["content_type"]


def test_manifest_includes_prior_close_snapshot() -> None:
    prior = {
        "close_id": "33333333-3333-3333-3333-333333333333",
        "start_date": "2024-04-01",
        "end_date": "2025-03-31",
    }
    manifest = build_manifest(
        _close(), _entity(), {}, {"equal_to_accounting_year": True}, prior, GENERATED_AT
    )
    assert manifest["prior_close"] == prior


def test_working_papers_xlsx_tabs_and_integer_values() -> None:
    sheets = {
        "Trial Balance": [["Code", "Debit"], ["4000", 100_000]],
        "Profit and Loss": [["Section", "Amount"], ["Revenue", 100_000]],
    }
    data = build_working_papers_xlsx(sheets)
    workbook = load_workbook(io.BytesIO(data))
    assert workbook.sheetnames == ["Trial Balance", "Profit and Loss"]
    ws = workbook["Trial Balance"]
    assert ws["A1"].value == "Code"
    assert ws["A2"].value == "4000"
    assert ws["B2"].value == 100_000
    assert isinstance(ws["B2"].value, int)


def test_xlsx_trial_balance_totals_tie_to_csv() -> None:
    report = {
        "report_type": "trial_balance",
        "start_date": "2025-04-01",
        "end_date": "2026-03-31",
        "accounts": [
            {
                "account_code": "1200",
                "account_name": "Bank",
                "category": "Asset",
                "debit_amount": 100_000,
                "credit_amount": 40_000,
                "net_amount": 60_000,
            },
            {
                "account_code": "4000",
                "account_name": "Sales",
                "category": "Revenue",
                "debit_amount": 0,
                "credit_amount": 60_000,
                "net_amount": -60_000,
            },
        ],
        "total_debits": 100_000,
        "total_credits": 100_000,
        "difference": 0,
        "balanced": True,
    }
    payload = {
        "report_type": "trial_balance",
        "report": report,
        "entity_name": "Acme Ltd",
        "currency": "GBP",
    }
    csv_text = render_report_csv(payload)
    csv_rows = list(csv.reader(io.StringIO(csv_text)))
    totals_row = next(row for row in csv_rows if len(row) > 3 and row[1] == "Totals")
    assert _pence(totals_row[2]) == report["total_debits"]
    assert _pence(totals_row[3]) == report["total_credits"]

    sheet_rows = trial_balance_sheet_rows(report)
    workbook = load_workbook(
        io.BytesIO(build_working_papers_xlsx({"Trial Balance": sheet_rows}))
    )
    ws = workbook["Trial Balance"]
    values = [[cell for cell in row] for row in ws.iter_rows(values_only=True)]
    xlsx_totals = next(row for row in values if row[1] == "Totals")
    assert xlsx_totals[3] == report["total_debits"]
    assert xlsx_totals[4] == report["total_credits"]
    assert sum(row[3] for row in values[1:] if row[1] == "Totals") == 100_000


def test_build_zip_contents_under_folder() -> None:
    archive_bytes = build_zip(
        "acme-ltd-2026-03-31",
        {"00-README.txt": b"readme", "manifest.json": b"{}"},
    )
    with zipfile.ZipFile(io.BytesIO(archive_bytes)) as archive:
        names = archive.namelist()
        assert names == [
            "acme-ltd-2026-03-31/00-README.txt",
            "acme-ltd-2026-03-31/manifest.json",
        ]
        assert archive.read(names[0]) == b"readme"


# ---------------------------------------------------------------------------
# Filing-period helpers
# ---------------------------------------------------------------------------


def test_select_filing_period_prefers_exact_match() -> None:
    exact = _filing_period(date(2025, 4, 1), date(2026, 3, 31))
    other = _filing_period(date(2025, 1, 1), date(2025, 12, 31))
    chosen = select_filing_period(
        [other, exact], date(2025, 4, 1), date(2026, 3, 31)
    )
    assert chosen is exact


def test_select_filing_period_latest_ending_within_year() -> None:
    early = _filing_period(date(2025, 4, 1), date(2025, 9, 30))
    late = _filing_period(date(2025, 10, 1), date(2026, 2, 28))
    beyond = _filing_period(date(2025, 10, 1), date(2026, 6, 30))
    chosen = select_filing_period(
        [early, late, beyond], date(2025, 4, 1), date(2026, 3, 31)
    )
    assert chosen is late


def test_select_filing_period_falls_back_to_latest_overlap() -> None:
    overlap = _filing_period(date(2025, 10, 1), date(2026, 9, 30))
    older = _filing_period(date(2024, 10, 1), date(2026, 6, 30))
    unrelated = _filing_period(date(2023, 1, 1), date(2023, 12, 31))
    chosen = select_filing_period(
        [older, overlap, unrelated], date(2025, 4, 1), date(2026, 3, 31)
    )
    assert chosen is overlap


def test_select_filing_period_returns_none_when_none_match() -> None:
    unrelated = _filing_period(date(2023, 1, 1), date(2023, 12, 31))
    assert (
        select_filing_period(
            [unrelated], date(2025, 4, 1), date(2026, 3, 31)
        )
        is None
    )
    assert select_filing_period([], date(2025, 4, 1), date(2026, 3, 31)) is None


def test_ct_apportionment_splits_across_31_march() -> None:
    activity = [
        {"date": date(2026, 2, 10), "profit_minor": 40_000},
        {"date": "2026-03-31", "profit_minor": 15_000},
        {"date": date(2026, 5, 1), "amount": 25_000},
        {"date": date(2026, 9, 30), "profit_minor": -5_000},
    ]
    splits = ct_apportionment(
        "uk_ct", date(2026, 1, 1), date(2026, 12, 31), activity
    )
    assert splits == [
        {
            "start": "2026-01-01",
            "end": "2026-03-31",
            "profit_minor": 55_000,
        },
        {
            "start": "2026-04-01",
            "end": "2026-12-31",
            "profit_minor": 20_000,
        },
    ]
    assert sum(split["profit_minor"] for split in splits) == 75_000


def test_ct_apportionment_empty_for_non_crossing_or_other_regime() -> None:
    activity = [{"date": date(2026, 2, 10), "profit_minor": 10_000}]
    assert (
        ct_apportionment(
            "uk_ct", date(2025, 4, 1), date(2026, 3, 31), activity
        )
        == []
    )
    assert (
        ct_apportionment(
            "uk_income_tax", date(2026, 1, 1), date(2026, 12, 31), activity
        )
        == []
    )


def test_filing_accounts_status_provisional_logic() -> None:
    filing_end = date(2026, 9, 30)
    assert filing_accounts_status(filing_end, []) is True
    assert filing_accounts_status(filing_end, [date(2026, 3, 31)]) is True
    assert (
        filing_accounts_status(
            filing_end, [date(2026, 3, 31), date(2026, 9, 30)]
        )
        is False
    )
    assert filing_accounts_status(filing_end, [date(2026, 12, 31)]) is False


# ---------------------------------------------------------------------------
# README / HTML / no-secrets
# ---------------------------------------------------------------------------


def _scan_sentinels(files: dict[str, bytes], sentinels: list[str]) -> list[str]:
    leaked: list[str] = []
    for filename, data in files.items():
        for sentinel in sentinels:
            if sentinel.encode("utf-8") in data:
                leaked.append(f"{filename}:{sentinel}")
    return leaked


def test_readme_contains_warning_period_and_filing_info() -> None:
    filing = {
        "regime": "uk_ct",
        "label": "CT period 2026-01-01 to 2026-12-31",
        "start_date": "2026-01-01",
        "end_date": "2026-12-31",
        "equal_to_accounting_year": False,
        "provisional": True,
        "missing_periods": [{"start": "2026-10-01", "end": "2026-12-31"}],
        "ct_apportionment": [
            {"start": "2026-01-01", "end": "2026-03-31", "profit_minor": 55_000}
        ],
    }
    readme = build_readme(
        entity_name="Acme Ltd",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        pack_version=1,
        generated_at=GENERATED_AT,
        filing_snapshot=filing,
        prior_snapshot=None,
        included_files=["00-README.txt", "01-trial-balance.csv"],
        optional_files_omitted=["12-fixed-asset-register.csv"],
        omitted_notes=["08-aged-receivables.pdf omitted: cash basis"],
    )
    assert NOT_STATUTORY_WARNING in readme
    assert CLOSING_JOURNAL_EXCLUSION_NOTE in readme
    assert "Entity: Acme Ltd" in readme
    assert "Period: year ending 2026-12-31 (2026-01-01 to 2026-12-31)" in readme
    assert "Filing period differs from the accounting year." in readme
    assert PROVISIONAL_HEADING in readme
    assert "Missing closed accounting periods: 2026-10-01 to 2026-12-31" in readme
    assert "profit 550.00" in readme
    assert "No prior close exists; no prior-year comparatives are included." in readme
    assert "08-aged-receivables.pdf omitted" in readme
    assert "- 01-trial-balance.csv" in readme
    assert "- 12-fixed-asset-register.csv" in readme


def test_readme_states_equal_filing_and_prior_comparatives() -> None:
    filing = {
        "regime": "uk_ct",
        "label": "CT period",
        "start_date": "2025-04-01",
        "end_date": "2026-03-31",
        "equal_to_accounting_year": True,
        "provisional": False,
    }
    prior = {
        "close_id": "prior-close-id",
        "end_date": "2025-03-31",
    }
    readme = build_readme(
        entity_name="Acme Ltd",
        start_date=date(2025, 4, 1),
        end_date=date(2026, 3, 31),
        pack_version=2,
        generated_at=GENERATED_AT,
        filing_snapshot=filing,
        prior_snapshot=prior,
        included_files=["00-README.txt"],
        optional_files_omitted=[],
    )
    assert "Filing period equals the accounting year." in readme
    assert "Prior-year comparatives included from prior close prior-close-id" in readme
    assert "PROVISIONAL" not in readme


def test_missing_sentinel_scan_finds_nothing_in_pack_surfaces(monkeypatch) -> None:
    sentinel = "sk-test-SENTINEL-9f3a7c"
    monkeypatch.setenv("OPENAI_API_KEY", sentinel)
    monkeypatch.setenv("ANTHROPIC_API_KEY", sentinel)
    manifest = build_manifest(
        _close(),
        _entity(),
        {"00-README.txt": b"hello"},
        {"equal_to_accounting_year": True},
        None,
        GENERATED_AT,
    )
    files = {
        "manifest.json": manifest_bytes(manifest),
        "00-README.txt": b"hello",
    }
    assert _scan_sentinels(files, [sentinel]) == []


def test_closing_journal_html_escapes_text() -> None:
    html = render_closing_journal_html(
        entity_name="<b>Acme & Co</b>",
        start_date=date(2025, 4, 1),
        end_date=date(2026, 3, 31),
        journal_description="<script>alert(1)</script>",
        journal_lines=[
            [
                "2026-03-31",
                "4000",
                "Sales <img src=x>",
                100_000,
                0,
                "Close & zero",
            ]
        ],
    )
    assert "&lt;b&gt;Acme &amp; Co&lt;/b&gt;" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "Sales &lt;img src=x&gt;" in html
    assert "<script>" not in html
    assert "<img" not in html
    assert "1000.00" in html


def test_closing_journal_html_zero_activity_note() -> None:
    html = render_closing_journal_html(
        entity_name="Acme Ltd",
        start_date=date(2025, 4, 1),
        end_date=date(2026, 3, 31),
        journal_description="No closing journal (zero activity close)",
        journal_lines=[],
    )
    assert "No closing journal (zero activity close)" in html


def test_filing_period_html_escapes_and_marks_provisional() -> None:
    html = render_filing_period_html(
        entity_name="Acme <Ltd>",
        label="CT & period",
        regime="uk_ct",
        start_date="2025-10-01",
        end_date="2026-09-30",
        provisional=True,
        tb_rows=[["Code", "Account", "Debit"], ["4000", "<Sales>", 100_000]],
        pl_rows=[["Section", "Code", "Account", "Amount"], ["Revenue", "4000", "Sales", 100_000]],
        bs_rows=None,
        ct_apportionment_rows=[
            {"start": "2025-10-01", "end": "2026-03-31", "profit_minor": 60_000}
        ],
        missing_periods=[{"start": "2026-04-01", "end": "2026-09-30"}],
    )
    assert FILING_PERIOD_PDF_HEADING in html
    assert "PROVISIONAL — filing period extends beyond closed accounting years" in html
    assert "Acme &lt;Ltd&gt;" in html
    assert "CT &amp; period" in html
    assert "&lt;Sales&gt;" in html
    assert "600.00" in html
    assert "Balance sheet is not available" in html
    assert "<Ltd>" not in html


def test_balance_sheet_rows_use_amount_and_tie_to_subtotal() -> None:
    report = {
        "report_type": "balance_sheet",
        "as_of_date": "2026-03-31",
        "current_assets": {
            "section_name": "Current Assets",
            "accounts": [
                {
                    "account_code": "1200",
                    "account_name": "Bank Current Account",
                    "amount": 60_000,
                }
            ],
            "subtotal": 60_000,
        },
        "fixed_assets": {"accounts": [], "subtotal": 0},
        "current_liabilities": {"accounts": [], "subtotal": 0},
        "long_term_liabilities": {"accounts": [], "subtotal": 0},
        "equity": {
            "section_name": "Capital and Reserves",
            "accounts": [
                {
                    "account_code": "3000",
                    "account_name": "Retained Earnings",
                    "amount": 60_000,
                }
            ],
            "subtotal": 60_000,
        },
        "total_assets": 60_000,
        "total_liabilities": 0,
        "total_liabilities_and_equity": 60_000,
        "balanced": True,
    }
    rows = balance_sheet_sheet_rows(report)
    bank = next(row for row in rows if row[1] == "1200")
    assert bank == ["Current Assets", "1200", "Bank Current Account", 60_000]
    subtotal = next(
        row for row in rows if row[0] == "Current Assets" and "total" in str(row[2]).lower()
    )
    assert bank[3] == subtotal[3] == report["current_assets"]["subtotal"]
    retained = next(row for row in rows if row[1] == "3000")
    assert retained[3] == 60_000

    # Legacy ``balance`` key still works as a fallback.
    legacy = report["current_assets"]["accounts"][0]
    legacy.pop("amount")
    legacy["balance"] = 42_000
    legacy_rows = balance_sheet_sheet_rows(report)
    assert next(row for row in legacy_rows if row[1] == "1200")[3] == 42_000


def test_profit_and_loss_rows_from_filtered_totals() -> None:
    account_id = uuid.UUID("44444444-4444-4444-4444-444444444444")
    account_totals = {
        account_id: (
            {
                "code": "4000",
                "name": "Sales Revenue",
                "category": "Revenue",
                "type": "Revenue",
            },
            100_000,
        ),
        uuid.UUID("55555555-5555-5555-5555-555555555555"): (
            {
                "code": "5000",
                "name": "Operating Expenses",
                "category": "Expense",
                "type": "Expense",
            },
            -40_000,
        ),
    }
    report = _assemble_pl_dict(
        account_totals,
        start_date=date(2025, 4, 1),
        end_date=date(2026, 3, 31),
        framework="uk-gaap",
        basis="accrual",
        generated_at=GENERATED_AT,
    )
    assert report["revenue"]["section_name"] == "Turnover"
    assert report["revenue"]["subtotal"] == 100_000
    assert report["expenses"]["section_name"] == "Administrative Expenses"
    assert report["expenses"]["subtotal"] == 40_000
    assert report["gross_profit"] == 100_000
    assert report["net_profit"] == 60_000
    assert report["basis"] == "accrual"
    assert report["framework"] == "uk-gaap"

    rows = profit_and_loss_sheet_rows(report)
    assert next(row for row in rows if row[1] == "4000")[3] == 100_000
    assert next(row for row in rows if row[1] == "5000")[3] == 40_000
    net_row = next(row for row in rows if row[2] == "Net Profit")
    assert net_row[3] == 60_000


def _pdf_stream_text(data: bytes) -> str:
    streams = re.findall(rb"stream\n(.*?)\nendstream", data, re.DOTALL)
    return "\n".join(chunk.decode("cp1252", "replace") for chunk in streams)


def test_minimal_pdf_fallback_is_well_formed() -> None:
    data = _minimal_pdf_bytes("<h1>Hello &amp; world</h1>")
    assert data.startswith(b"%PDF-1.4")
    assert data.rstrip().endswith(b"%%EOF")
    assert b"Hello & world" in data
    stream_text = _pdf_stream_text(data)
    assert "Hello & world" in stream_text
    assert PDF_FALLBACK_LABEL in stream_text
    assert b"/Type /Pages" in data
    assert b"/Type /Page " in data
    assert b"xref" in data


def test_minimal_pdf_fallback_strips_css_and_scripts() -> None:
    html = (
        "<!DOCTYPE html><html><head><title>Report</title>"
        "<style>.secret-css{color:red}body{font-family:Helvetica;}</style>"
        "</head><body>"
        "<style>p{display:none}</style>"
        "<script>alert('secret-js')</script>"
        "<h1>Profit &amp; Loss</h1><p>Revenue: 1000.00</p>"
        "<table><tr><td>Bank</td><td>600.00</td></tr></table>"
        "</body></html>"
    )
    data = _minimal_pdf_bytes(html)
    assert data.startswith(b"%PDF-1.4")
    assert data.rstrip().endswith(b"%%EOF")
    stream_text = _pdf_stream_text(data)
    assert "Profit & Loss" in stream_text
    assert "Revenue: 1000.00" in stream_text
    assert "Bank" in stream_text and "600.00" in stream_text
    assert "secret-css" not in stream_text
    assert "color:red" not in stream_text
    assert "font-family" not in stream_text
    assert "secret-js" not in stream_text
    assert "display:none" not in stream_text
    assert PDF_FALLBACK_LABEL in stream_text


def test_minimal_pdf_fallback_renders_long_documents_without_truncation() -> None:
    paragraphs = "".join(
        f"<p>Line {index:03d} ledger value {index}</p>"
        for index in range(1, 121)
    )
    long_line = "Long " + ("x" * 240) + " END-OF-LONG-LINE"
    html = f"<html><body>{paragraphs}<p>{long_line}</p></body></html>"
    data = _minimal_pdf_bytes(html)
    assert data.startswith(b"%PDF-1.4")
    assert data.rstrip().endswith(b"%%EOF")
    stream_text = _pdf_stream_text(data)
    assert "Line 001 ledger value 1" in stream_text
    assert "Line 120 ledger value 120" in stream_text
    assert "END-OF-LONG-LINE" in stream_text
    assert PDF_FALLBACK_LABEL in stream_text
    # Multi-page output: >80 lines must not be silently omitted.
    match = re.search(rb"/Type /Pages /Kids \[[^\]]*\] /Count (\d+)", data)
    assert match is not None
    assert int(match.group(1)) >= 2
