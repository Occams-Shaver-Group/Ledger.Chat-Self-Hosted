"""Report emails must read like a report, not like JSON.

The first scheduled email carried the raw JSON payload — the data, and useless
to a business owner on a phone. These tests pin the properties that make it
readable: pence become pounds, a list becomes a table, a boolean reads as
Yes/No, and internal ids stay out of the customer's inbox.
"""

from __future__ import annotations

from src.scheduler.render import render_html, render_text

PL = {
    "report_type": "profit_and_loss",
    "report": {
        "start_date": "2026-10-01",
        "end_date": "2026-10-31",
        "total_revenue": 1_234_56,
        "total_expenses": 234_56,
        "net_profit": 1_000_00,
        "balanced": True,
        "revenue": [
            {
                "account_id": "11111111-1111-1111-1111-111111111111",
                "account_code": "4000",
                "account_name": "Sales",
                "amount": 1_234_56,
            },
            {
                "account_id": "22222222-2222-2222-2222-222222222222",
                "account_code": "4010",
                "account_name": "Consulting",
                "amount": 500_00,
            },
        ],
    },
}


def test_money_is_rendered_as_pounds_not_pence() -> None:
    text = render_text(PL)

    assert "£1,234.56" in text
    assert "£1,000.00" in text
    assert "123456" not in text


def test_a_list_becomes_an_aligned_table() -> None:
    lines = render_text(PL).splitlines()
    header = next(line for line in lines if "Account Code" in line)

    assert "Account Name" in header
    assert "Amount" in header
    # right-aligned money under a wide column, and no internal ids
    assert "11111111-1111" not in text_of(PL)
    assert any("Sales" in line and "£1,234.56" in line for line in lines)


def text_of(payload: dict) -> str:
    return render_text(payload)


def test_booleans_read_as_answers() -> None:
    assert "Balanced: Yes" in render_text(PL)


def test_the_title_and_period_are_in_the_body() -> None:
    text = render_text(PL, title="Profit & Loss: 2026-10-01 to 2026-10-31")

    assert text.startswith("Profit & Loss: 2026-10-01 to 2026-10-31")
    assert "2026-10-01" in text


def test_html_escapes_content_and_tabulates() -> None:
    payload = {
        "report_type": "profit_and_loss",
        "report": {
            "note": "<script>alert(1)</script>",
            "total_revenue": 100,
            "lines": [{"account_name": "Sales & marketing", "amount": 100}],
        },
    }

    html = render_html(payload, title="P&L")

    assert "<script>" not in html
    assert "&lt;script&gt;" in html
    assert "Sales &amp; marketing" in html
    assert "<table" in html
    assert "£1.00" in html


def test_a_balance_sheet_renders_with_nested_sections() -> None:
    payload = {
        "report_type": "balance_sheet",
        "report": {
            "as_of_date": "2026-10-31",
            "current_assets": {
                "total": 500_00,
                "accounts": [{"account_name": "Bank", "balance": 500_00}],
            },
            "total_assets": 500_00,
            "total_liabilities": 100_00,
            "total_equity": 400_00,
        },
    }

    text = render_text(payload)

    assert "CURRENT ASSETS" in text
    assert "Bank" in text
    assert "£500.00" in text
    assert "£400.00" in text


def test_an_empty_report_does_not_crash_or_print_json() -> None:
    text = render_text({"report_type": "trial_balance", "report": {}})

    assert "{" not in text
    assert "Report: Trial Balance" in text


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
                "rendered body",
                attachment_name="pl.json",
                attachment_bytes=b'{"raw": true}',
                inline_attachment=False,
            )
        )

    payload = post.await_args.args[1]
    assert "rendered body" in payload["text"]
    assert '{"raw": true}' not in payload["text"]
