"""F63-5 A — one currency map, one money formatter.

Every display in the product formats through ``services.currency``. These
tests pin the three jurisdiction currencies, the unknown-code rule (the CODE
is printed, never a guessed symbol) and the legacy rule (no code = GBP), plus
the byte-identical one-argument ``format_pence`` the old callers rely on.
"""

from __future__ import annotations

from src.services.currency import (
    CURRENCIES,
    Currency,
    currency_for,
    format_money,
    locale_for,
    symbol_for,
)
from src.services.formatting import format_pence


def test_the_map_is_the_three_jurisdiction_currencies() -> None:
    assert set(CURRENCIES) == {"GBP", "USD", "EUR"}
    assert CURRENCIES["GBP"] == Currency("GBP", "\u00a3", "en-GB")
    assert CURRENCIES["USD"] == Currency("USD", "$", "en-US")
    assert CURRENCIES["EUR"] == Currency("EUR", "\u20ac", "de-DE")


def test_known_codes_resolve_to_symbol_and_locale() -> None:
    assert (symbol_for("GBP"), locale_for("GBP")) == ("\u00a3", "en-GB")
    assert (symbol_for("USD"), locale_for("USD")) == ("$", "en-US")
    assert (symbol_for("EUR"), locale_for("EUR")) == ("\u20ac", "de-DE")
    # The stored code is the fact; case is presentation noise.
    assert symbol_for("usd") == "$"


def test_an_unknown_code_prints_the_code_not_a_symbol() -> None:
    """An unknown code prints the code (JPY 1,234.56), never a symbol.

    A wrong symbol on a yen amount is worse than none at all.
    """
    jpy = currency_for("JPY")
    assert jpy == Currency("JPY", "JPY ", "en-GB")
    assert format_money(123_456, "JPY") == "JPY 1,234.56"
    assert "$" not in format_money(123_456, "JPY")
    assert "\u00a3" not in format_money(123_456, "JPY")


def test_none_is_the_legacy_gbp_book() -> None:
    assert currency_for(None).code == "GBP"
    assert symbol_for(None) == "\u00a3"
    assert locale_for(None) == "en-GB"
    assert format_money(1_234, None) == "\u00a312.34"


def test_the_three_formats() -> None:
    assert format_money(123_456, "GBP") == "\u00a31,234.56"
    assert format_money(123_456, "USD") == "$1,234.56"
    assert format_money(123_456, "EUR") == "\u20ac1,234.56"
    assert format_money(0, "USD") == "$0.00"


def test_negatives_put_the_sign_before_the_symbol() -> None:
    assert format_money(-500, "EUR") == "-\u20ac5.00"
    assert format_money(-500, "USD") == "-$5.00"
    assert format_money(-12_345_678, "GBP") == "-\u00a3123,456.78"


def test_none_amount_is_empty_not_zero() -> None:
    assert format_money(None) == ""
    assert format_money(None, "USD") == ""


def test_format_pence_one_argument_calls_are_unchanged() -> None:
    """The old callers keep their exact output, byte for byte."""
    cases = {
        0: "\u00a30.00",
        1: "\u00a30.01",
        5000: "\u00a350.00",
        123_456: "\u00a31,234.56",
        -5000: "-\u00a350.00",
        None: "",
    }
    for amount, expected in cases.items():
        assert format_pence(amount) == expected


def test_format_pence_delegates_to_the_one_formatter() -> None:
    assert format_pence(123_456, "USD") == "$1,234.56"
    assert format_pence(-500, "EUR") == "-\u20ac5.00"
    assert format_pence(1_234, "JPY") == "JPY 12.34"
