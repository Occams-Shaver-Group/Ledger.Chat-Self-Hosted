"""The one currency table and the one money formatter (Contract F63-5).

``entities.currency`` is authoritative (one currency per company, no FX), and
every display — the invoice PDF, the report emails, the UI — formats money
through this module. Nothing else formats an amount: a second formatter is
how a USD company ends up with a pounds invoice.

**``None`` means GBP** — the legacy book (the pre-F63 rows and the unscoped
"main" ledger) had no currency column, so a missing code formats as pounds.

**An unknown code prints the CODE, never a guessed symbol.** ``currency_for``
returns ``Currency(code, symbol=code + " ", locale="en-GB")``, so
``format_money(123456, "JPY")`` is ``"JPY 1,234.56"``. A wrong ``$`` on a yen
amount is worse than no symbol: the number next to the code is still exact.

Amounts are integer pence (F63-4); the map is a table, so a fourth currency is
one line. Zero-decimal currencies (JPY) need a ``minor_units`` field and are
out of scope.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Currency:
    """How one ISO 4217 code is written on screen: symbol and locale."""

    code: str
    symbol: str
    locale: str


#: The supported currencies. Adding one is a one-line change; see the module
#: docstring for why a zero-decimal currency needs more than a line.
CURRENCIES: dict[str, Currency] = {
    "GBP": Currency("GBP", "\u00a3", "en-GB"),
    "USD": Currency("USD", "$", "en-US"),
    "EUR": Currency("EUR", "\u20ac", "de-DE"),
}


def currency_for(code: str | None) -> Currency:
    """Resolve a stored currency code.

    ``None`` (and a blank string — the same legacy absence) means **GBP**.
    A code that is not in :data:`CURRENCIES` is returned with the CODE as its
    symbol plus a trailing space — ``"JPY 1,234.56"`` — never a guessed
    symbol — and the UK locale.
    """
    if code is None:
        return CURRENCIES["GBP"]
    text = str(code).strip()
    if not text:
        return CURRENCIES["GBP"]
    known = CURRENCIES.get(text.upper())
    if known is not None:
        return known
    return Currency(text, f"{text} ", "en-GB")


def symbol_for(code: str | None) -> str:
    """The display symbol for ``code`` (the code itself + a space if unknown)."""
    return currency_for(code).symbol


def locale_for(code: str | None) -> str:
    """The display locale for ``code`` (``en-GB`` when unknown)."""
    return currency_for(code).locale


def format_money(pence: int | None, code: str | None = "GBP") -> str:
    """Format integer pence as ``<sign><symbol><amount>``.

    ``None`` → ``""``. The sign comes first, so a refund reads ``-$5.00`` and
    never ``$-5.00``. Two decimals and thousands separators always; pence are
    integers (never floats — the arithmetic is ``/ 100`` for display only,
    every stored amount stays an integer).
    """
    if pence is None:
        return ""
    currency = currency_for(code)
    sign = "-" if pence < 0 else ""
    major = abs(pence) / 100
    return f"{sign}{currency.symbol}{major:,.2f}"


class CurrencyMismatchError(ValueError):
    """A money record named a currency its entity does not keep books in."""

    def __init__(self, requested: str, entity_currency: str) -> None:
        self.requested = requested
        self.entity_currency = entity_currency
        super().__init__(
            f"currency {requested} does not match the entity's "
            f"{entity_currency} — one company keeps one set of books"
        )


def effective_currency(
    requested: str | None, entity_currency: str | None
) -> str:
    """The ONE currency a money record may carry: the entity's.

    ``requested`` is a client hint. With an entity it must equal the entity's
    currency or it is refused: a USD invoice on a GBP entity is not a
    formatting problem, it is a second book. Without an entity (legacy global
    mode) the request stands and GBP remains the default.
    """
    requested = (requested or "").strip().upper() or None
    if entity_currency is None:
        return requested or "GBP"
    if requested is not None and requested != entity_currency:
        raise CurrencyMismatchError(requested, entity_currency)
    return entity_currency
