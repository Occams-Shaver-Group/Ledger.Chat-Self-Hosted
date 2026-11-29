"""F63-6 H1 — a scheduled email prints the book's own line names.

The renderer hard-coded "Revenue" / "Net profit", so a uk-gaap book's email
disagreed with its JSON ("Turnover" / "Net Profit") and an IFRS book's email
said "Net profit" where the JSON said "Profit for the Period". The payload
already carries the words (``section_name``, ``gross_profit_label``,
``net_profit_label``); the renderer now reads them, in the text and HTML
bodies alike. Numbers are untouched.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

import pytest

from src.scheduler.render import render_html, render_text
from src.services.report_presentation import labels_for
from src.validators.report import PnLSection, ProfitAndLossReport

NOW = datetime(2026, 11, 29, 9, 0, 0, tzinfo=timezone.utc)


def _section(name: str, rows: list[tuple[str, str, int]]) -> PnLSection:
    return PnLSection(
        section_name=name,
        accounts=[
            {
                "account_id": str(uuid.uuid4()),
                "account_code": code,
                "account_name": account,
                "amount": amount,
            }
            for code, account, amount in rows
        ],
        subtotal=sum(amount for _, _, amount in rows),
    )


def _payload(framework: str) -> dict:
    """A payload exactly as ``ReportService.run_pl`` serialises it."""
    labels = labels_for(framework)
    report = ProfitAndLossReport(
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31),
        revenue=_section(labels["revenue"], [("4000", "Sales", 890_000)]),
        direct_costs=_section(labels["direct_costs"], [("5110", "Freight", 4_000)]),
        gross_profit=886_000,
        gross_profit_label=labels["gross_profit"],
        expenses=_section(labels["expenses"], [("6000", "Rent", 153_000)]),
        net_profit=733_000,
        net_profit_label=labels["net_profit"],
        framework=framework,
        generated_at=NOW,
    )
    return {"report_type": "profit_and_loss", "report": report.model_dump()}


@pytest.mark.parametrize("framework", ["uk-gaap", "ifrs", "us-gaap"])
def test_the_text_body_uses_the_payloads_labels(framework: str) -> None:
    labels = labels_for(framework)
    text = render_text(_payload(framework))

    assert labels["revenue"] in text
    assert labels["direct_costs"] in text
    assert labels["expenses"] in text
    assert labels["gross_profit"] in text
    assert labels["net_profit"] in text


def test_a_uk_gaap_email_says_turnover_and_net_profit() -> None:
    text = render_text(_payload("uk-gaap"))
    html = render_html(_payload("uk-gaap"))

    assert "Turnover" in text and "Net Profit" in text
    assert "Net profit" not in text, "the UK book never says 'Net profit'"
    assert "Turnover" in html and "Net Profit" in html
    assert "Net profit" not in html
    assert ">Revenue<" not in html


def test_an_ifrs_email_says_profit_for_the_period() -> None:
    text = render_text(_payload("ifrs"))
    html = render_html(_payload("ifrs"))

    assert "Profit for the Period" in text
    assert "Net profit" not in text
    assert "Profit for the Period" in html
    assert "Net profit" not in html


def test_a_us_gaap_email_says_net_income() -> None:
    text = render_text(_payload("us-gaap"))
    html = render_html(_payload("us-gaap"))

    assert "Net Income" in text
    assert "Net profit" not in text
    assert "Net Income" in html
    assert "Cost of Revenue" in html


def test_the_labels_change_the_words_not_the_numbers() -> None:
    for framework in ("uk-gaap", "us-gaap", "ifrs"):
        text = render_text(_payload(framework))
        assert "8,860.00" in text, "gross profit 8,860.00"
        assert "7,330.00" in text, "net profit 7,330.00"


def test_a_payload_without_labels_still_renders_words() -> None:
    """An older stored payload has no labels: the legacy wording, no blanks."""
    payload = _payload("uk-gaap")
    payload["report"]["revenue"].pop("section_name", None)
    payload["report"].pop("gross_profit_label", None)
    payload["report"].pop("net_profit_label", None)

    text = render_text(payload)

    assert "Revenue" in text
    assert "Gross profit" in text
    assert "Net profit" in text
