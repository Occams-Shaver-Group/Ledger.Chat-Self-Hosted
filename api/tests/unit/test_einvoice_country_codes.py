"""F64-2d — ISO 3166-1 normalisation for e-invoices (BR-CL-14)."""

from __future__ import annotations

import pytest

from src.services.e_invoice import (
    EInvoiceCountryError,
    EInvoiceService,
    iso_country,
)
from tests.unit.test_e_invoice import _build, _invoice


def test_common_names_map_to_their_codes() -> None:
    assert iso_country("United Kingdom", "seller") == "GB"
    assert iso_country("  united kingdom ", "seller") == "GB"
    assert iso_country("Germany", "buyer") == "DE"
    assert iso_country("United States of America", "buyer") == "US"


def test_two_letter_codes_pass_through_uppercased() -> None:
    assert iso_country("gb", "seller") == "GB"
    assert iso_country("IE", "buyer") == "IE"


def test_empty_values_stay_empty() -> None:
    assert iso_country(None, "seller") is None
    assert iso_country("   ", "seller") is None


def test_an_unknown_value_is_refused_by_name() -> None:
    with pytest.raises(EInvoiceCountryError) as refused:
        iso_country("Westeros", "buyer")
    assert refused.value.code == "country_not_iso"
    assert "buyer" in refused.value.message
    assert "Westeros" in refused.value.message


@pytest.mark.asyncio
async def test_the_generated_documents_carry_the_iso_code() -> None:
    # The F57-style entity stores "United Kingdom".
    from tests.unit.test_e_invoice import _entity

    entity = _entity(country="United Kingdom")
    document = await _build(_invoice(), entity=entity)

    cii = EInvoiceService.to_cii(document).decode()
    ubl = EInvoiceService.to_ubl(document).decode()

    assert "United Kingdom" not in cii
    assert "United Kingdom" not in ubl
    assert "GB" in cii and "GB" in ubl
