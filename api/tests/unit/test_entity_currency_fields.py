"""F63-5 B — the entity response carries its presentation pair.

The UI must not keep its own symbol map: ``GET /entities`` already returns
the entity, so ``EntityResponse`` derives ``currency_symbol`` and
``currency_locale`` from the stored ``currency`` on every response.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

# The services package must load before the validators module: importing a
# validator first walks into the pre-existing
# ``validators.entity`` → services → ``entity_service`` → ``validators.entity``
# cycle. Same order as ``test_entity_jurisdiction`` uses.
from src.services import currency as _currency  # noqa: F401  (import order)
from src.validators.entity import EntityResponse

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _stored(currency: str) -> SimpleNamespace:
    """A row as SQLAlchemy hands it over (duck-typed is enough)."""
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Acme Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=False,
        currency=currency,
        ledger_name="entity-test",
        created_by=uuid.uuid4(),
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def test_a_usd_entity_exposes_the_dollar_and_the_us_locale() -> None:
    response = EntityResponse.model_validate(_stored("USD"))
    assert (response.currency_symbol, response.currency_locale) == ("$", "en-US")


def test_a_gbp_entity_exposes_the_pound_and_the_uk_locale() -> None:
    response = EntityResponse.model_validate(_stored("GBP"))
    assert (response.currency_symbol, response.currency_locale) == (
        "\u00a3",
        "en-GB",
    )


def test_a_eur_entity_exposes_the_euro_and_the_german_locale() -> None:
    response = EntityResponse.model_validate(_stored("EUR"))
    assert (response.currency_symbol, response.currency_locale) == (
        "\u20ac",
        "de-DE",
    )


def test_an_unknown_stored_code_prints_the_code() -> None:
    """A currency the map has never heard of is shown as its code."""
    response = EntityResponse.model_validate(_stored("JPY"))
    assert response.currency_symbol == "JPY "
    assert response.currency_locale == "en-GB"


def test_the_pair_is_derived_not_client_supplied() -> None:
    """A payload claiming a symbol cannot override the stored code."""
    response = EntityResponse.model_validate(
        {
            **_stored("USD").__dict__,
            "currency_symbol": "\u00a3",
            "currency_locale": "en-GB",
        }
    )
    assert (response.currency_symbol, response.currency_locale) == ("$", "en-US")
