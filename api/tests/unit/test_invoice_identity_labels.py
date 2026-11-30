"""F63-6 C — the invoice names the seller in that jurisdiction's words.

GB prints ``Company No`` / ``VAT``; the US prints ``EIN`` / ``Sales tax
permit``; an EU member prints ``Registration No`` / ``VAT ID``; an unknown
jurisdiction keeps the GB wording. The values themselves live in the same two
fields they always did, and a missing value still prints no line.
"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.invoice_service import InvoiceService
from src.services.report_presentation import identity_labels_for

# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------

GB_LABELS = {"number": "Company No", "tax": "VAT"}
US_LABELS = {"number": "EIN", "tax": "Sales tax permit"}
EU_LABELS = {"number": "Registration No", "tax": "VAT ID"}


def test_gb_labels() -> None:
    assert identity_labels_for("GB", "vat") == GB_LABELS


@pytest.mark.parametrize("country", ["DE", "FR", "IE", "NL"])
def test_eu_member_labels(country: str) -> None:
    assert identity_labels_for(country, "vat") == EU_LABELS


def test_us_labels() -> None:
    assert identity_labels_for("US", "sales_tax") == US_LABELS


@pytest.mark.parametrize("unknown", [None, "", "ZZ", "  "])
def test_unknown_jurisdiction_prints_the_gb_wording(unknown) -> None:
    assert identity_labels_for(unknown, "vat") == GB_LABELS
    assert identity_labels_for(unknown, None) == GB_LABELS


# ---------------------------------------------------------------------------
# The rendered invoice
# ---------------------------------------------------------------------------


def _invoice() -> SimpleNamespace:
    line = SimpleNamespace(
        description="Consulting",
        vat_rate="20%",
        quantity=1,
        unit_price=100_000,
        vat_amount=20_000,
        line_total=120_000,
        reverse_charge=False,
    )
    return SimpleNamespace(
        reference="INV-2026-0007",
        status="draft",
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 7, 27),
        currency="GBP",
        contact=None,
        notes=None,
        subtotal=100_000,
        vat_total=20_000,
        total=120_000,
        lines=[line],
    )


def _seller(**overrides) -> SimpleNamespace:
    values = {
        "name": "Acme Widgets Inc",
        "address_line1": "1 Main Street",
        "address_line2": None,
        "city": "Columbus",
        "postcode": "OH 43215",
        "country": "United States",
        "company_number": "12-3456789",
        "vat_registered": True,
        "vat_number": "OH-998877",
        "email": None,
        "phone": None,
        "jurisdiction": "US",
        "tax_system": "sales_tax",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


async def _render(monkeypatch, seller: SimpleNamespace) -> str:
    monkeypatch.setattr(
        InvoiceService, "_resolve_invoice_seller", AsyncMock(return_value=seller)
    )
    return await InvoiceService.render_invoice_html(AsyncMock(), _invoice())


@pytest.mark.asyncio
async def test_a_us_invoice_prints_the_ein_and_never_company_no(monkeypatch) -> None:
    html = await _render(monkeypatch, _seller())

    assert "EIN: 12-3456789" in html
    assert "Company No" not in html
    # The header and the footer both use the jurisdiction's words.
    assert html.count("EIN: ") == 2
    assert "Sales tax permit: OH-998877" in html


@pytest.mark.asyncio
async def test_a_gb_invoice_still_prints_company_no_and_vat(monkeypatch) -> None:
    html = await _render(
        monkeypatch,
        _seller(
            name="Acme Ltd",
            country="United Kingdom",
            city="London",
            postcode="E1 1AA",
            company_number="01234567",
            vat_number="GB123456789",
            jurisdiction="GB",
            tax_system="vat",
        ),
    )

    assert "Company No: 01234567" in html
    assert "VAT: GB123456789" in html
    assert "EIN" not in html
    assert "Registration No" not in html


@pytest.mark.asyncio
async def test_an_eu_invoice_prints_vat_id_and_registration_no(monkeypatch) -> None:
    html = await _render(
        monkeypatch,
        _seller(
            name="Beispiel GmbH",
            country="Germany",
            city="Berlin",
            postcode="10115",
            company_number="HRB 12345",
            vat_number="DE123456789",
            jurisdiction="DE",
        ),
    )

    assert "Registration No: HRB 12345" in html
    assert "VAT ID: DE123456789" in html
    assert "Company No" not in html
    assert "EIN" not in html


@pytest.mark.asyncio
async def test_a_missing_value_prints_no_line(monkeypatch) -> None:
    html = await _render(
        monkeypatch,
        _seller(company_number=None, vat_registered=False, vat_number=None),
    )

    assert "EIN" not in html
    assert "Company No" not in html
    assert "Sales tax permit" not in html
    assert "VAT ID" not in html
    # The bare "VAT" column/total rows are layout, not a seller identity line.
    assert "VAT:" not in html


@pytest.mark.asyncio
async def test_a_seller_without_a_jurisdiction_prints_the_gb_wording(monkeypatch) -> None:
    seller = _seller(name="Legacy Ltd", country="United Kingdom")
    del seller.jurisdiction
    del seller.tax_system

    html = await _render(monkeypatch, seller)

    assert "Company No: 12-3456789" in html
    assert "VAT: OH-998877" in html
    assert "EIN" not in html


@pytest.mark.asyncio
async def test_a_us_seller_with_no_postal_country_prints_the_united_states(
    monkeypatch,
) -> None:
    """Issue #15 — the last-resort seller country follows the jurisdiction.

    ``country`` is NOT NULL, so this only guards an empty value; the literal
    that used to stand here (``"United Kingdom"``) is the same UK default
    that marked a US company as British in the Company tab. A US seller with
    no address prints United States, never the UK.
    """
    html = await _render(monkeypatch, _seller(country=None))

    assert "United States" in html
    assert "United Kingdom" not in html
