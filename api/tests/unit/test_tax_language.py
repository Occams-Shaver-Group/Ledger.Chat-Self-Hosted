"""Issue #17 — the platform says the tax word its jurisdiction uses.

The Company Details forms, the invoice composer and the rendered PDF all
printed the UK word ``VAT`` for every company, so a US LLC created on
``sales_tax`` / ``us-gaap`` read as a UK book in its own details page and on
every invoice it issued. The word belongs to the tax SYSTEM, not to the
template: GB and every EU member say VAT, the US says Sales tax.

:data:`src.services.report_presentation.TAX_LABELS` is the one table; the
entity response, the setup options and the invoice renderer all read it, so
the form and the document cannot disagree.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

# The services package must load before the validators module: importing a
# validator first walks into the pre-existing
# ``validators.entity`` → services → ``entity_service`` → ``validators.entity``
# cycle. Same order as ``test_entity_currency_fields`` uses.
from src.services import currency as _currency  # noqa: F401  (import order)
from src.services.invoice_service import InvoiceService
from src.services.report_presentation import tax_labels_for
from src.validators.entity import EntityResponse

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


def test_a_vat_jurisdiction_says_vat() -> None:
    labels = tax_labels_for("GB", "vat")
    assert labels["tax"] == "VAT"
    assert labels["rate"] == "VAT rate"
    assert labels["number"] == "VAT number"
    assert labels["scheme"] == "VAT scheme"
    assert labels["registered"] == "VAT registered"
    assert labels["registration"] == "VAT registration"


@pytest.mark.parametrize("country", ["GB", "DE", "FR", "IE", "NL"])
def test_every_vat_country_says_vat(country: str) -> None:
    assert tax_labels_for(country)["tax"] == "VAT"


def test_a_sales_tax_jurisdiction_says_sales_tax() -> None:
    labels = tax_labels_for("US", "sales_tax")
    assert labels["tax"] == "Sales tax"
    assert labels["rate"] == "Sales tax rate"
    assert labels["number"] == "Sales tax permit"
    assert labels["registered"] == "Sales tax registered"


def test_the_jurisdiction_profile_supplies_the_system_when_it_is_omitted() -> None:
    """A caller with only the entity's jurisdiction still gets the US word."""
    assert tax_labels_for("US")["tax"] == "Sales tax"
    assert tax_labels_for("de")["tax"] == "VAT"


def test_an_explicit_system_wins_over_the_jurisdiction() -> None:
    assert tax_labels_for("US", "vat")["tax"] == "VAT"
    assert tax_labels_for("GB", "sales_tax")["tax"] == "Sales tax"


@pytest.mark.parametrize("unknown", [None, "", "ZZ", "  "])
def test_an_unknown_jurisdiction_keeps_the_legacy_vat_wording(unknown) -> None:
    """The pre-jurisdiction book printed VAT; an unknown one must not guess."""
    assert tax_labels_for(unknown, None)["tax"] == "VAT"
    assert tax_labels_for(unknown, "unheard-of")["tax"] == "VAT"


def test_a_tax_free_entity_is_not_called_vat() -> None:
    assert tax_labels_for("US", "none")["tax"] == "Tax"


def test_the_table_is_copied_not_shared() -> None:
    labels = tax_labels_for("US")
    labels["tax"] = "Mutated"
    assert tax_labels_for("US")["tax"] == "Sales tax"


# ---------------------------------------------------------------------------
# The entity response carries the words (the Company tab reads them)
# ---------------------------------------------------------------------------


def _stored(**overrides) -> SimpleNamespace:
    values = {
        "id": uuid.uuid4(),
        "name": "Trumpland",
        "legal_type": "llc",
        "framework": "us-gaap",
        "fiscal_year_start": "01-01",
        "vat_registered": False,
        "currency": "USD",
        "ledger_name": "entity-test",
        "created_by": uuid.uuid4(),
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
        "jurisdiction": "US",
        "tax_system": "sales_tax",
        "country": "United States",
        "company_number": "12-3456789",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_a_us_entity_response_says_sales_tax() -> None:
    response = EntityResponse.model_validate(_stored())
    assert response.tax_labels["tax"] == "Sales tax"
    assert response.tax_labels["number"] == "Sales tax permit"
    # The seller registration number is an EIN, not a Company No.
    assert response.identity_labels == {"number": "EIN", "tax": "Sales tax permit"}


def test_a_gb_entity_response_says_vat() -> None:
    response = EntityResponse.model_validate(
        _stored(
            legal_type="limited_company",
            framework="uk-gaap",
            fiscal_year_start="04-06",
            currency="GBP",
            jurisdiction="GB",
            tax_system="vat",
            country="United Kingdom",
        )
    )
    assert response.tax_labels["tax"] == "VAT"
    assert response.identity_labels == {"number": "Company No", "tax": "VAT"}


def test_an_entity_without_a_jurisdiction_keeps_the_legacy_words() -> None:
    stored = _stored()
    del stored.jurisdiction
    del stored.tax_system
    response = EntityResponse.model_validate(stored)
    assert response.tax_labels["tax"] == "VAT"
    assert response.identity_labels["tax"] == "VAT"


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
        "vat_registered": False,
        "vat_number": None,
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
async def test_a_us_invoice_never_prints_vat(monkeypatch) -> None:
    """Issue #17 — the reported company is US and its PDF said VAT."""
    html = await _render(monkeypatch, _seller())

    assert "Sales tax rate" in html
    assert "Sales tax" in html
    # The identity line prints the EIN, not a VAT registration.
    assert "EIN: 12-3456789" in html
    # No UK tax word survives anywhere in the document.
    assert "VAT" not in html


@pytest.mark.asyncio
async def test_a_gb_invoice_still_prints_vat(monkeypatch) -> None:
    html = await _render(
        monkeypatch,
        _seller(
            name="Acme Ltd",
            country="United Kingdom",
            city="London",
            postcode="E1 1AA",
            company_number="01234567",
            vat_registered=True,
            vat_number="GB123456789",
            jurisdiction="GB",
            tax_system="vat",
        ),
    )

    assert "VAT rate" in html
    assert "VAT: GB123456789" in html
    assert "Sales tax" not in html


@pytest.mark.asyncio
async def test_an_eu_invoice_says_vat(monkeypatch) -> None:
    html = await _render(
        monkeypatch,
        _seller(
            name="Beispiel GmbH",
            country="Germany",
            city="Berlin",
            postcode="10115",
            company_number="HRB 12345",
            vat_registered=True,
            vat_number="DE123456789",
            jurisdiction="DE",
            tax_system="vat",
        ),
    )

    assert "VAT rate" in html
    assert "VAT ID: DE123456789" in html
    assert "Sales tax" not in html


@pytest.mark.asyncio
async def test_a_reverse_charge_note_uses_the_same_word(monkeypatch) -> None:
    """A note that says VAT on a US invoice is the same defect."""
    invoice = _invoice()
    invoice.lines[0].reverse_charge = True
    monkeypatch.setattr(
        InvoiceService, "_resolve_invoice_seller", AsyncMock(return_value=_seller())
    )
    html = await InvoiceService.render_invoice_html(AsyncMock(), invoice)

    assert "Reverse charge: Sales tax to be accounted for by the recipient." in html
    assert "VAT" not in html


@pytest.mark.asyncio
async def test_a_buyer_tax_number_prints_the_jurisdictions_word(monkeypatch) -> None:
    """GB keeps its "VAT: <number>" line; a US invoice must not print it."""
    invoice = _invoice()
    invoice.contact = SimpleNamespace(
        name="Buckeye Supplies LLC",
        company=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="United States",
        vat_number="OH-445566",
    )
    monkeypatch.setattr(
        InvoiceService, "_resolve_invoice_seller", AsyncMock(return_value=_seller())
    )
    html = await InvoiceService.render_invoice_html(AsyncMock(), invoice)

    assert "Sales tax: OH-445566" in html
    assert "VAT" not in html


@pytest.mark.asyncio
async def test_a_gb_buyer_tax_number_still_prints_vat(monkeypatch) -> None:
    """The GB layout is untouched: the buyer line keeps its "VAT:" wording."""
    invoice = _invoice()
    invoice.contact = SimpleNamespace(
        name="Widgets Ltd",
        company=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="United Kingdom",
        vat_number="GB999999999",
    )
    monkeypatch.setattr(
        InvoiceService,
        "_resolve_invoice_seller",
        AsyncMock(
            return_value=_seller(
                name="Acme Ltd",
                country="United Kingdom",
                city="London",
                postcode="E1 1AA",
                company_number="01234567",
                jurisdiction="GB",
                tax_system="vat",
            )
        ),
    )
    html = await InvoiceService.render_invoice_html(AsyncMock(), invoice)

    assert "VAT: GB999999999" in html


# ---------------------------------------------------------------------------
# The chat tool that lists the chart of accounts
# ---------------------------------------------------------------------------


class _AccountRow:
    """The slice of AccountResponse ``_coa_list`` renders."""

    def model_dump(self) -> dict:
        return {
            "code": "1000",
            "name": "Bank Current Account",
            "category": "Asset",
            "type": "Bank",
            "vat_rate": None,
        }


async def _coa_table(labels: dict[str, str] | None) -> str:
    from src.services import tool_executor
    from src.services.coa_service import CoaService

    original = CoaService.list_accounts
    CoaService.list_accounts = AsyncMock(return_value=[_AccountRow()])
    token = tool_executor._DISPLAY_TAX_LABELS.set(labels)
    try:
        result = await tool_executor._coa_list(AsyncMock(), {})
    finally:
        tool_executor._DISPLAY_TAX_LABELS.reset(token)
        CoaService.list_accounts = original
    return result["formatted"]


@pytest.mark.asyncio
async def test_the_coa_table_header_uses_the_entitys_tax_word() -> None:
    """Issue #17 — a chat answer is the company's books on screen.

    The chart-of-accounts table's rate column read "VAT" for a US book; it
    must use the same word the invoice and the Company tab use.
    """
    table = await _coa_table(tax_labels_for("US"))

    assert "| Sales tax |" in table
    assert "VAT" not in table


@pytest.mark.asyncio
async def test_the_coa_table_keeps_vat_without_a_company_context() -> None:
    assert "| VAT |" in await _coa_table(None)
