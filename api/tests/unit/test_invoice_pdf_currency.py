"""F63-5 C — the invoice PDF prints the invoice's own currency.

The currency CODE row is a fact the customer needs and stays; the symbol in
front of every amount is presentation and follows ``invoice.currency``. No
amount, VAT line or layout moves.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

from src.services.invoice_service import InvoiceService


def _invoice(currency: str) -> SimpleNamespace:
    line = SimpleNamespace(
        description="Consulting",
        vat_rate="20%",
        quantity=2,
        unit_price=100_000,
        vat_amount=40_000,
        line_total=240_000,
        reverse_charge=False,
    )
    return SimpleNamespace(
        reference="INV-2026-0001",
        status="draft",
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 7, 27),
        currency=currency,
        contact=None,
        notes=None,
        subtotal=200_000,
        vat_total=40_000,
        total=240_000,
        lines=[line],
    )


def _seller() -> SimpleNamespace:
    return SimpleNamespace(
        name="Acme Ltd",
        address_line1="1 High Street",
        address_line2=None,
        city="London",
        postcode="E1 1AA",
        country="United Kingdom",
        company_number=None,
        vat_registered=True,
        vat_number="GB123456789",
        email=None,
        phone=None,
    )


async def _render(monkeypatch, currency: str) -> str:
    monkeypatch.setattr(
        InvoiceService, "_resolve_invoice_seller", AsyncMock(return_value=_seller())
    )
    return await InvoiceService.render_invoice_html(AsyncMock(), _invoice(currency))


async def test_a_usd_invoice_prints_dollars_and_no_pounds(monkeypatch) -> None:
    html = await _render(monkeypatch, "USD")

    assert "$2,400.00" in html
    assert "$1,000.00" in html
    assert "\u00a3" not in html
    # The CODE stays: it is the legal fact, not decoration.
    assert "USD" in html


async def test_a_gbp_invoice_prints_pounds_and_no_dollars(monkeypatch) -> None:
    html = await _render(monkeypatch, "GBP")

    assert "\u00a32,400.00" in html
    assert "$" not in html
    assert "GBP" in html


async def test_an_eur_invoice_prints_euros(monkeypatch) -> None:
    html = await _render(monkeypatch, "EUR")

    assert "\u20ac2,400.00" in html
    assert "\u00a3" not in html
    assert "EUR" in html


async def test_an_unknown_code_prints_the_code_beside_the_amount(monkeypatch) -> None:
    html = await _render(monkeypatch, "JPY")

    assert "JPY 2,400.00" in html
    assert "\u00a3" not in html
    assert "$" not in html
