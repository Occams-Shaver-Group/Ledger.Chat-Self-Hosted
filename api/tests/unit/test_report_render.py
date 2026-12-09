"""Report emails must read like financial statements, not like JSON.

The first scheduled email carried the raw payload; the second laid it out
generically and printed `Section Name: Revenue` under a REVENUE heading, an
ACCOUNTS sub-heading and a column of em-dashes. These tests pin the layout an
accountant would recognise: section, rows, rule, subtotal, and the totals
that matter (gross profit, net profit, the balance check).
"""

from __future__ import annotations

import csv
import io
import re

import pytest

from src.scheduler.render import render_html, render_text

PL = {
    "report_type": "profit_and_loss",
    "report": {
        "start_date": "2026-10-01",
        "end_date": "2026-10-31",
        "comparison": False,
        "revenue": {
            "section_name": "Revenue",
            "accounts": [
                {"account_code": "4000", "account_name": "Sales - Standard Rated", "amount": 790_000},
                {"account_code": "4030", "account_name": "Sales - Exempt", "amount": 100_000},
            ],
            "subtotal": 890_000,
        },
        "direct_costs": {
            "section_name": "Direct Costs",
            "accounts": [
                {"account_code": "5110", "account_name": "Freight & Delivery", "amount": 4_000},
            ],
            "subtotal": 4_000,
        },
        "gross_profit": 886_000,
        "expenses": {
            "section_name": "Expenses",
            "accounts": [
                {"account_code": "6000", "account_name": "Rent & Rates", "amount": 100_000},
                {"account_code": "6050", "account_name": "Office Supplies", "amount": 53_000},
            ],
            "subtotal": 153_000,
        },
        "net_profit": 733_000,
        "generated_at": "2026-11-28T12:55:12.760056+00:00",
    },
}

BS = {
    "report_type": "balance_sheet",
    "report": {
        "as_of_date": "2026-10-31",
        "current_assets": {
            "section_name": "Current Assets",
            "accounts": [{"account_code": "1200", "account_name": "Bank", "balance": 500_000}],
            "subtotal": 500_000,
        },
        "fixed_assets": {"section_name": "Fixed Assets", "accounts": [], "subtotal": 0},
        "total_assets": 500_000,
        "current_liabilities": {
            "section_name": "Current Liabilities",
            "accounts": [{"account_code": "2100", "account_name": "Trade Creditors", "balance": 100_000}],
            "subtotal": 100_000,
        },
        "long_term_liabilities": {"section_name": "Long-term", "accounts": [], "subtotal": 0},
        "total_liabilities": 100_000,
        "equity": {
            "section_name": "Equity",
            "accounts": [{"account_code": "3000", "account_name": "Retained Earnings", "balance": 400_000}],
            "subtotal": 400_000,
        },
        "total_equity": 400_000,
        "total_liabilities_and_equity": 500_000,
    },
}

TB = {
    "report_type": "trial_balance",
    "report": {
        "start_date": "2026-10-01",
        "end_date": "2026-10-31",
        "accounts": [
            {"account_code": "1200", "account_name": "Bank", "debit_amount": 500_000, "credit_amount": 0},
            {"account_code": "4000", "account_name": "Sales", "debit_amount": 0, "credit_amount": 500_000},
        ],
        "total_debits": 500_000,
        "total_credits": 500_000,
        "difference": 0,
        "balanced": True,
    },
}


def test_the_pl_reads_as_a_statement() -> None:
    text = render_text(PL)

    assert text.startswith("Profit & Loss")
    assert "1 October 2026 to 31 October 2026" in text
    assert "Revenue" in text and "Total revenue" in text
    assert "Gross profit" in text and "8,860.00" in text
    assert "Net profit" in text and "7,330.00" in text
    # the dump artefacts are gone
    assert "Section Name" not in text
    assert "Previous" not in text
    assert "{" not in text


def test_the_pl_totals_sit_under_a_rule_not_on_a_row() -> None:
    lines = render_text(PL).splitlines()
    revenue_total = next(i for i, line in enumerate(lines) if line.startswith("Total revenue"))

    assert lines[revenue_total - 1].startswith("─")


def test_a_balance_sheet_shows_the_check() -> None:
    text = render_text(BS)

    assert text.startswith("Balance Sheet")
    assert "As at 31 October 2026" in text
    assert "Total assets" in text and "5,000.00" in text
    assert "Total equity" in text
    assert "Total liabilities and equity" in text
    assert "Balanced: yes" in text


def test_an_out_of_balance_sheet_says_so_loudly() -> None:
    broken = {**BS, "report": {**BS["report"], "total_liabilities_and_equity": 499_900}}

    assert "OUT OF BALANCE by 1.00" in render_text(broken)


def test_a_trial_balance_has_debit_and_credit_columns() -> None:
    text = render_text(TB)

    assert "Trial Balance" in text
    assert "Debit" in text and "Credit" in text
    assert "Totals" in text
    assert "Balanced: yes" in text


def test_an_aged_receivables_report_summarises_buckets() -> None:
    payload = {
        "report_type": "aged_ar",
        "report": {
            "as_of_date": "2026-10-31",
            "buckets": [
                {"bucket": "0-30", "count": 1, "total": 120_000},
                {"bucket": "31-60", "count": 0, "total": 0},
            ],
            "lines": [
                {
                    "invoice_reference": "INV-0001",
                    "contact_name": "Acme Ltd",
                    "due_date": "2026-10-15",
                    "days_overdue": 16,
                    "bucket": "0-30",
                    "outstanding": 120_000,
                }
            ],
            "total_outstanding": 120_000,
        },
    }

    text = render_text(payload)

    assert text.startswith("Aged Receivables")
    assert "0-30" in text and "1,200.00" in text
    assert "INV-0001" in text and "Acme Ltd" in text
    assert "Total" in text


def test_money_is_pounds_and_negatives_are_brackets() -> None:
    payload = {
        "report_type": "profit_and_loss",
        "report": {
            "start_date": "2026-10-01",
            "end_date": "2026-10-31",
            "revenue": {"accounts": [], "subtotal": -12_345},
            "net_profit": -12_345,
        },
    }

    text = render_text(payload)

    assert "(123.45)" in text
    assert "-123.45" not in text


def test_html_escapes_and_tabulates() -> None:
    payload = {
        "report_type": "profit_and_loss",
        "report": {
            "start_date": "2026-10-01",
            "end_date": "2026-10-31",
            "revenue": {
                "accounts": [
                    {"account_code": "4000", "account_name": "<script>x</script>", "amount": 100}
                ],
                "subtotal": 100,
            },
        },
    }

    html = render_html(payload)

    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "<table" in html
    assert "1.00" in html


def test_the_mailer_does_not_repeat_the_report_as_json(monkeypatch) -> None:
    """The body is rendered; inlining the raw payload as well defeats it."""
    import asyncio
    from unittest.mock import AsyncMock, patch

    from src.scheduler.mailer import send_email

    monkeypatch.setenv("AGENTMAIL_INBOX", "support@ledger-chat.com")
    monkeypatch.setenv("AGENTMAIL_VAULT_URL", "http://127.0.0.1:9012")
    monkeypatch.setenv(
        "AGENTMAIL_VAULT_SECRET_ID", "team:my-team/support@ledger-chat.com api key"
    )
    monkeypatch.delenv("SMTP_HOST", raising=False)

    with patch(
        "src.scheduler.agentmail.post_json",
        new_callable=AsyncMock,
        return_value=(200, "{}"),
    ) as post:
        asyncio.run(
            send_email(
                "owner@example.com",
                "P&L",
                render_text(PL),
                html=render_html(PL),
                attachment_name="pl.json",
                attachment_bytes=b'{"raw": true}',
                inline_attachment=False,
            )
        )

    payload = post.await_args.args[1]
    assert "Profit & Loss" in payload["text"]
    assert '{"raw": true}' not in payload["text"]
    assert "<table" in payload["html"]


# ---------------------------------------------------------------------------
# F64-1 — a cash P&L email states the basis and carries its bridge
# ---------------------------------------------------------------------------


def test_a_cash_pl_email_states_the_basis_and_the_bridge() -> None:
    import copy

    payload = copy.deepcopy(PL)
    payload["report"]["basis"] = "cash"
    payload["report"]["cash_basis"] = {
        "method": "settlement",
        "label": "Cash basis — settlement view",
        "complete": True,
        "accrual": {
            "revenue": 890_000,
            "direct_costs": 4_000,
            "expenses": 153_000,
            "net_profit": 733_000,
        },
        "cash": {
            "revenue": 700_000,
            "direct_costs": 4_000,
            "expenses": 153_000,
            "net_profit": 543_000,
        },
        "adjustment": {
            "revenue": -190_000,
            "direct_costs": 0,
            "expenses": 0,
            "net_profit": -190_000,
        },
    }

    text = render_text(payload)
    assert "Cash basis — settlement view" in text
    assert "Accrual net profit" in text
    assert "Cash adjustment" in text
    assert "Cash net profit" in text

    html = render_html(payload)
    assert "Cash basis — settlement view" in html
    assert "Accrual net profit" in html
    assert "Cash net profit" in html


def test_an_accrual_pl_email_carries_no_bridge() -> None:
    text = render_text(PL)
    assert "Cash basis" not in text
# D5 — printable reports: the same payload as CSV, HTML and PDF
# ---------------------------------------------------------------------------

from src.services.report_render import (  # noqa: E402 — D5 section
    render_report_csv,
    render_report_html,
    render_report_pdf,
    report_filename,
)


def _d5_pl() -> dict:
    return {
        "report_type": "profit_and_loss",
        "entity_name": "Northwind Traders Ltd",
        "currency": "GBP",
        "report": {
            "start_date": "2026-01-01",
            "end_date": "2026-06-30",
            "basis": "accrual",
            "revenue": {
                "section_name": "Revenue",
                "accounts": [
                    {"account_code": "4000", "account_name": "Sales - Standard Rated", "amount": 790_000},
                    {"account_code": "4030", "account_name": "Sales - Exempt", "amount": 100_000},
                ],
                "subtotal": 890_000,
            },
            "direct_costs": {
                "section_name": "Direct Costs",
                "accounts": [
                    {"account_code": "5110", "account_name": "Freight & Delivery", "amount": 4_000},
                ],
                "subtotal": 4_000,
            },
            "gross_profit": 886_000,
            "gross_profit_label": "Gross Profit",
            "expenses": {
                "section_name": "Expenses",
                "accounts": [
                    {"account_code": "6000", "account_name": "Rent & Rates", "amount": 100_000},
                    {"account_code": "6050", "account_name": "Office Supplies", "amount": 53_000},
                ],
                "subtotal": 153_000,
            },
            "net_profit": 733_000,
            "net_profit_label": "Net Profit",
            "generated_at": "2026-07-01T09:30:00+00:00",
        },
    }


def _d5_bs() -> dict:
    return {
        "report_type": "balance_sheet",
        "entity_name": "Northwind Traders Ltd",
        "currency": "GBP",
        "report": {
            "as_of_date": "2026-06-30",
            "basis": "accrual",
            "current_assets": {
                "section_name": "Current Assets",
                "accounts": [
                    {"account_code": "1200", "account_name": "Bank", "balance": 500_000},
                    {"account_code": "1100", "account_name": "Trade Debtors", "balance": 150_000},
                ],
                "subtotal": 650_000,
            },
            "fixed_assets": {
                "section_name": "Fixed Assets",
                "accounts": [
                    {"account_code": "1500", "account_name": "Equipment", "balance": 200_000},
                ],
                "subtotal": 200_000,
            },
            "total_assets": 850_000,
            "current_liabilities": {
                "section_name": "Current Liabilities",
                "accounts": [
                    {"account_code": "2100", "account_name": "Trade Creditors", "balance": 250_000},
                ],
                "subtotal": 250_000,
            },
            "long_term_liabilities": {
                "section_name": "Long-term Liabilities",
                "accounts": [
                    {"account_code": "2200", "account_name": "Bank Loan", "balance": 100_000},
                ],
                "subtotal": 100_000,
            },
            "total_liabilities": 350_000,
            "equity": {
                "section_name": "Equity",
                "accounts": [
                    {"account_code": "3000", "account_name": "Retained Earnings", "balance": 500_000},
                ],
                "subtotal": 500_000,
            },
            "total_equity": 500_000,
            "total_liabilities_and_equity": 850_000,
            "balanced": True,
            "generated_at": "2026-07-01T09:30:00+00:00",
        },
    }


def _d5_tb() -> dict:
    return {
        "report_type": "trial_balance",
        "entity_name": "Northwind Traders Ltd",
        "currency": "GBP",
        "report": {
            "start_date": "2026-01-01",
            "end_date": "2026-06-30",
            "basis": "accrual",
            "accounts": [
                {"account_code": "1200", "account_name": "Bank", "debit_amount": 500_000, "credit_amount": 0},
                {"account_code": "4000", "account_name": "Sales", "debit_amount": 0, "credit_amount": 500_000},
            ],
            "total_debits": 500_000,
            "total_credits": 500_000,
            "difference": 0,
            "balanced": True,
            "generated_at": "2026-07-01T09:30:00+00:00",
        },
    }


def _d5_ar() -> dict:
    return {
        "report_type": "aged_ar",
        "entity_name": "Northwind Traders Ltd",
        "currency": "GBP",
        "report": {
            "as_of_date": "2026-06-30",
            "basis": "accrual",
            "buckets": [
                {"bucket": "0-30", "count": 1, "total": 120_000},
                {"bucket": "31-60", "count": 1, "total": 90_000},
            ],
            "lines": [
                {
                    "invoice_reference": "INV-0001",
                    "contact_name": "Acme Ltd",
                    "due_date": "2026-06-15",
                    "days_overdue": 15,
                    "bucket": "0-30",
                    "outstanding": 120_000,
                },
                {
                    "invoice_reference": "INV-0002",
                    "contact_name": "Beta Ltd",
                    "due_date": "2026-05-20",
                    "days_overdue": 41,
                    "bucket": "31-60",
                    "outstanding": 90_000,
                },
            ],
            "total_outstanding": 210_000,
            "generated_at": "2026-07-01T09:30:00+00:00",
        },
    }


def _d5_ap() -> dict:
    return {
        "report_type": "aged_ap",
        "entity_name": "Northwind Traders Ltd",
        "currency": "GBP",
        "report": {
            "as_of_date": "2026-06-30",
            "basis": "accrual",
            "buckets": [
                {"bucket": "0-30", "count": 1, "total": 90_000},
            ],
            "lines": [
                {
                    "transaction_reference": "BILL-0001",
                    "account_name": "Trade Creditors",
                    "effective_date": "2026-06-01",
                    "days_overdue": 29,
                    "bucket": "0-30",
                    "outstanding": 90_000,
                }
            ],
            "total_outstanding": 90_000,
            "generated_at": "2026-07-01T09:30:00+00:00",
        },
    }


_D5_PAYLOADS = {
    "profit_and_loss": _d5_pl,
    "balance_sheet": _d5_bs,
    "trial_balance": _d5_tb,
    "aged_ar": _d5_ar,
    "aged_ap": _d5_ap,
}


def _d5_total(html: str, label: str) -> int:
    """Read the golden total from the row the template marks for it."""
    row = re.search(
        rf'<tr[^>]*data-total="{re.escape(label)}"[^>]*>',
        html,
    )
    assert row is not None, f"no total row {label!r}"
    amount = re.search(r'data-amount="(-?\d+)"', row.group(0))
    assert amount is not None, f"total row {label!r} carries no data-amount"
    return int(amount.group(1))


@pytest.mark.parametrize(
    ("report_type", "headings", "rows", "total_label", "total"),
    [
        (
            "profit_and_loss",
            ["Revenue", "Direct Costs", "Expenses"],
            ["4000", "4030", "5110", "6000", "6050"],
            "net_profit",
            733_000,
        ),
        (
            "balance_sheet",
            ["Current Assets", "Fixed Assets", "Current Liabilities", "Long-term Liabilities", "Equity"],
            ["1200", "1100", "1500", "2100", "2200", "3000"],
            "total_assets",
            850_000,
        ),
        (
            "trial_balance",
            ["Debit GBP", "Credit GBP"],
            ["1200", "4000"],
            "total_debits",
            500_000,
        ),
        (
            "aged_ar",
            ["Aging buckets", "Outstanding invoices"],
            ["INV-0001", "INV-0002"],
            "total_outstanding",
            210_000,
        ),
        (
            "aged_ap",
            ["Aging buckets", "Outstanding bills"],
            ["BILL-0001", "Trade Creditors"],
            "total_outstanding",
            90_000,
        ),
    ],
)
def test_each_shape_renders_its_headings_rows_and_golden_total(
    report_type: str,
    headings: list[str],
    rows: list[str],
    total_label: str,
    total: int,
) -> None:
    html = render_report_html(_D5_PAYLOADS[report_type]())

    for heading in headings:
        assert heading in html, f"{report_type}: missing heading {heading!r}"
    for row in rows:
        assert row in html, f"{report_type}: missing row {row!r}"
    assert _d5_total(html, total_label) == total


def test_the_pl_also_renders_its_other_golden_totals() -> None:
    html = render_report_html(_d5_pl())

    assert _d5_total(html, "revenue_subtotal") == 890_000
    assert _d5_total(html, "direct_costs_subtotal") == 4_000
    assert _d5_total(html, "expenses_subtotal") == 153_000
    assert _d5_total(html, "gross_profit") == 886_000
    assert _d5_total(html, "net_profit") == 733_000


def test_the_balance_sheet_renders_its_balance_check() -> None:
    html = render_report_html(_d5_bs())

    assert _d5_total(html, "total_liabilities") == 350_000
    assert _d5_total(html, "equity_subtotal") == 500_000
    assert _d5_total(html, "total_liabilities_and_equity") == 850_000
    assert "Balanced: yes" in html


def test_the_header_names_the_entity_period_basis_currency_and_stamp() -> None:
    html = render_report_html(_d5_pl())

    assert "Northwind Traders Ltd" in html
    assert "1 January 2026 to 30 June 2026" in html
    assert "Accrual" in html
    assert "GBP" in html
    assert "1 July 2026 09:30 UTC" in html


def test_a_hostile_company_and_account_name_are_escaped() -> None:
    payload = _d5_pl()
    hostile = '<img src=file:///etc/passwd>'
    payload["entity_name"] = hostile
    payload["report"]["revenue"]["accounts"][0]["account_name"] = hostile

    html = render_report_html(payload)

    assert "<img" not in html, "hostile name became a live tag"
    assert "&lt;img src=file:///etc/passwd&gt;" in html
    assert hostile not in html


def test_csv_has_the_same_rows_and_decimal_totals() -> None:
    payload = _d5_pl()
    text = render_report_csv(payload)
    rows = list(csv.reader(io.StringIO(text)))

    assert ["Entity", "Northwind Traders Ltd"] in rows
    assert ["Revenue", "4000", "Sales - Standard Rated", "7900.00"] in rows
    assert ["Revenue", "4030", "Sales - Exempt", "1000.00"] in rows
    assert ["Direct Costs", "5110", "Freight & Delivery", "40.00"] in rows
    assert ["Expenses", "6000", "Rent & Rates", "1000.00"] in rows
    assert ["Expenses", "6050", "Office Supplies", "530.00"] in rows
    assert ["", "", "Gross Profit", "8860.00"] in rows
    assert ["", "", "Net Profit", "7330.00"] in rows
    # Pence never leak into a CSV amount cell: the payload total is pence,
    # the printed amount is a decimal string.
    assert all("733000" not in cell for row in rows for cell in row)


def test_csv_for_every_shape_marks_the_same_golden_total() -> None:
    expected = {
        "profit_and_loss": "7330.00",
        "balance_sheet": "8500.00",
        "trial_balance": "5000.00",
        "aged_ar": "2100.00",
        "aged_ap": "900.00",
    }
    for report_type, amount in expected.items():
        text = render_report_csv(_D5_PAYLOADS[report_type]())
        assert amount in text, f"{report_type}: missing total {amount}"


def test_pdf_calls_the_invoice_renderer_once_with_the_html(monkeypatch) -> None:
    """A stub returns ``b"%PDF-fake"`` — no real PDF is claimed (V11)."""
    calls: list[str] = []

    def _stub(html: str) -> bytes:
        calls.append(html)
        return b"%PDF-fake"

    monkeypatch.setattr(
        "src.services.invoice_service.render_pdf_bytes",
        _stub,
    )

    out = render_report_pdf(_d5_pl())

    assert out == b"%PDF-fake"
    assert len(calls) == 1
    assert "Profit &amp; Loss" in calls[0]
    assert 'data-total="net_profit"' in calls[0]


def test_multi_currency_is_rendered_per_asset_never_summed() -> None:
    payload = {
        "report_type": "profit_and_loss",
        "report": {
            "start_date": "2026-01-01",
            "end_date": "2026-06-30",
            "basis": "accrual",
            "generated_at": "2026-07-01T09:30:00+00:00",
        },
        "assets": [
            {
                "asset": "GBP",
                "report": {
                    "revenue": {
                        "section_name": "Revenue",
                        "accounts": [{"account_code": "4000", "account_name": "Sales", "amount": 100_000}],
                        "subtotal": 100_000,
                    },
                    "direct_costs": {"section_name": "Direct Costs", "accounts": [], "subtotal": 0},
                    "gross_profit": 100_000,
                    "expenses": {"section_name": "Expenses", "accounts": [], "subtotal": 0},
                    "net_profit": 100_000,
                },
            },
            {
                "asset": "USD",
                "report": {
                    "revenue": {
                        "section_name": "Revenue",
                        "accounts": [{"account_code": "4000", "account_name": "Sales", "amount": 50_000}],
                        "subtotal": 50_000,
                    },
                    "direct_costs": {"section_name": "Direct Costs", "accounts": [], "subtotal": 0},
                    "gross_profit": 50_000,
                    "expenses": {"section_name": "Expenses", "accounts": [], "subtotal": 0},
                    "net_profit": 50_000,
                },
            },
        ],
    }

    html = render_report_html(payload)

    assert "Asset: GBP" in html and "Asset: USD" in html
    totals = [
        int(value)
        for value in re.findall(
            r'data-total="net_profit" data-amount="(-?\d+)"', html
        )
    ]
    assert totals == [100_000, 50_000]
    assert "150000" not in html, "two assets were summed into one total"
    assert "£1,000.00" in html and "$500.00" in html

    text = render_report_csv(payload)
    assert "1000.00" in text and "500.00" in text
    assert "1500.00" not in text, "two assets were summed into one CSV total"


def test_report_filename_carries_the_type_and_period() -> None:
    assert (
        report_filename(_d5_pl(), "csv")
        == "profit_and_loss-2026-01-01-to-2026-06-30.csv"
    )
    assert (
        report_filename(_d5_bs(), "pdf")
        == "balance_sheet-as-of-2026-06-30.pdf"
    )


def test_csv_neutralises_formula_prefixes_but_keeps_numbers() -> None:
    """A hostile account name is text in Excel, while -123.45 stays numeric."""
    payload = _d5_pl()
    payload["report"]["expenses"]["accounts"][0]["account_name"] = (
        "=cmd|' /C calc'!A0"
    )
    payload["report"]["expenses"]["accounts"][0]["amount"] = -12_345

    text = render_report_csv(payload)

    assert "'=cmd|' /C calc'!A0" in text
    assert "\n=cmd" not in text
    assert "-123.45" in text
