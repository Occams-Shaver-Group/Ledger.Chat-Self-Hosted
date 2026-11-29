"""F63-5 — one company, one book: the entity's currency wins.

The pure rule the invoice and transaction services both call. A client's
currency is a HINT: it must equal the entity's or the write is refused, because
a USD invoice on a GBP entity is not a formatting problem — it is a second book
in the same ledger.
"""

from __future__ import annotations

import pytest

from src.services.currency import (
    CurrencyMismatchError,
    effective_currency,
    format_money,
)


def test_an_omitted_currency_inherits_the_entitys() -> None:
    assert effective_currency(None, "USD") == "USD"
    assert effective_currency("", "EUR") == "EUR"


def test_a_matching_currency_is_accepted_in_any_case() -> None:
    assert effective_currency("usd", "USD") == "USD"
    assert effective_currency(" GBP ", "GBP") == "GBP"


def test_a_differing_currency_is_refused_and_names_both() -> None:
    with pytest.raises(CurrencyMismatchError) as exc_info:
        effective_currency("GBP", "USD")
    assert exc_info.value.requested == "GBP"
    assert exc_info.value.entity_currency == "USD"
    assert "USD" in str(exc_info.value)


def test_the_legacy_unscoped_book_defaults_to_gbp() -> None:
    assert effective_currency(None, None) == "GBP"
    assert effective_currency("usd", None) == "USD"


def test_the_refusal_is_a_value_error_so_a_service_maps_it() -> None:
    # Both services catch ValueError-shaped errors; a bare Exception would
    # escape as a 500 instead of the documented 422.
    assert issubclass(CurrencyMismatchError, ValueError)


def test_the_formatter_used_by_the_refusal_message_is_the_one_formatter() -> None:
    # A guard against a second arithmetic sneaking in beside this rule.
    assert format_money(123456, "USD") == "$1,234.56"
    assert format_money(-500, "EUR") == "-€5.00"
