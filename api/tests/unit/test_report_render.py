"""Report emails must read like financial statements, not like JSON.

The first scheduled email carried the raw payload; the second laid it out
generically and printed `Section Name: Revenue` under a REVENUE heading, an
ACCOUNTS sub-heading and a column of em-dashes. These tests pin the layout an
accountant would recognise: section, rows, rule, subtotal, and the totals
that matter (gross profit, net profit, the balance check).
"""

from __future__ import annotations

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
