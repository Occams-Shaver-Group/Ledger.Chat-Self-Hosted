"""Tax rate arithmetic in integer basis points, and jurisdiction lookup.

The UK VAT engine keeps its own four labels (``20%``, ``5%``, ``0%``,
``exempt``) as :data:`UK_LABEL_BP`, but every amount calculation goes through
the basis points here — see :mod:`src.services.vat_math`. A four-entry map
cannot express 8.25%, which a US state + local blended rate needs, so this
module is the general one:

* a rate is an integer number of **basis points** — 2000 = 20%, 825 = 8.25%,
  so no float ever decides a penny;
* ``Decimal`` appears only to turn basis points back into something printable
  (:func:`bp_percent`), never in an amount calculation;
* rounding is always DOWN at the boundary, and ``net + tax == gross`` holds
  exactly, the same convention as :mod:`src.services.vat_math`.

:func:`find_rate` resolves "this country, this state, this locality" to the
most specific row in ``tax_jurisdictions`` and returns ``None`` when there is
no match — a missing rate is a fact for the caller to decide about, never an
exception.
"""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.tax import TaxJurisdiction

#: The four labels the UK VAT engine already understands, in basis points.
UK_LABEL_BP: dict[str, int] = {
    "20%": 2000,
    "5%": 500,
    "0%": 0,
    "exempt": 0,
}

_BP_PER_UNIT = 10_000

#: The highest rate a label may express: 100% = 10,000 basis points (Kolega
#: M33). Basis points feed INTEGER rate/amount columns, so an unbounded digit
#: run (``9999999999%``) used to become a nonsensical or overflowing tax
#: amount. No real tax rate is above 100%, so anything larger is refused
#: rather than carried into arithmetic.
MAX_RATE_BP = 10_000

#: ``20%``, ``8.25%``, ``0%`` — at most two decimal places, and ``exempt``.
#: The same shape ``InvoiceLineCreate.vat_rate`` accepts (Contract F63-4 C).
_RATE_LABEL_RE = re.compile(r"^(\d+)(?:\.(\d{1,2}))?%$")

#: More digits than this in the whole-number part cannot be <= 100%.
#: Checked BEFORE ``int()`` because Python refuses to convert a 4,301-digit
#: string (ValueError), which would surface as a 500 instead of a 422.
_MAX_WHOLE_DIGITS = 3


class UnknownTaxRateError(ValueError):
    """A rate label that is not a percentage and not ``exempt``.

    Raised instead of quietly charging nothing: F63-4 defect 1 was that
    ``19%`` and ``8.25%`` became 0% without a word.
    """


def parse_rate_label(label: str) -> int:
    """Basis points for a rate LABEL: ``'8.25%' -> 825``, ``'exempt' -> 0``.

    The label is the only thing a client sends; basis points are derived
    here, in integer arithmetic (no float ever touches the rate): the two
    decimal places are padded to hundredths and added to whole × 100.
    Anything that is not ``<number>[.<1-2 dp>]%`` or ``exempt`` raises
    :class:`UnknownTaxRateError` — a guess is worse than a refusal.

    Kolega M33: the result is capped at :data:`MAX_RATE_BP`. An unbounded
    digit run used to produce an unchecked basis-point rate that then fed
    Integer columns; a rate above 100% is not a rate, so it is refused at
    the one place every label passes through.
    """
    text = (label or "").strip()
    if text.lower() == "exempt":
        return 0
    match = _RATE_LABEL_RE.match(text)
    if match is None:
        raise UnknownTaxRateError(
            f"unknown tax rate label {label!r}: expected a percentage such as "
            "'20%' or '8.25%', or 'exempt'"
        )
    whole, fraction = match.group(1), match.group(2) or ""
    if len(whole) > _MAX_WHOLE_DIGITS:
        # Refuse before int(): a >4,300-digit string raises ValueError in
        # Python and would answer 500 instead of the label being invalid.
        raise UnknownTaxRateError(
            f"unknown tax rate label {label!r}: a rate may not exceed "
            f"{bp_percent(MAX_RATE_BP)}%"
        )
    bp = int(whole) * 100 + int(fraction.ljust(2, "0") or 0)
    if bp > MAX_RATE_BP:
        raise UnknownTaxRateError(
            f"unknown tax rate label {label!r}: a rate may not exceed "
            f"{bp_percent(MAX_RATE_BP)}%"
        )
    return bp


#: Where each tax system's collected liability lives in its chart.
TAX_LIABILITY_CODES: dict[str, str] = {"vat": "2210", "sales_tax": "2200"}

#: Where recoverable tax paid lives; only a VAT chart has the account.
INPUT_TAX_CODES: dict[str, str] = {"vat": "2220"}


def tax_liability_code(tax_system: str | None) -> str | None:
    """The account a sale's collected tax credits, per tax system (F63-4 D).

    ``vat -> '2210'``, ``sales_tax -> '2200'`` (``Sales Tax Payable``),
    ``none -> None``. One table, so an invoice builder cannot hard-code a UK
    code for a US entity.
    """
    return TAX_LIABILITY_CODES.get((tax_system or "").strip().lower())


def input_tax_code(tax_system: str | None) -> str | None:
    """The account recoverable tax paid debits; only VAT has one (``2220``)."""
    return INPUT_TAX_CODES.get((tax_system or "").strip().lower())


def rate_bp(rate: float | None) -> int:
    """Basis points for a fractional rate: ``0.0825 -> 825``, ``None -> 0``.

    The float is read through its shortest decimal spelling, so ``0.0825``
    lands on exactly 825 rather than on 824.999…; anything else would put
    binary rounding back into a number that is meant to be an integer.
    """
    if rate is None:
        return 0
    exact = Decimal(str(rate)) * _BP_PER_UNIT
    return int(exact.to_integral_value(rounding=ROUND_HALF_UP))


def bp_percent(bp: int) -> Decimal:
    """A basis-point rate as a percentage for display: ``825 -> 8.25``.

    Display only — amount arithmetic uses :func:`tax_from_net` and
    :func:`tax_from_gross`, which stay in integers.
    """
    return Decimal(bp) / 100


def tax_from_net(net_minor: int, bp: int) -> int:
    """Tax on a net amount in minor units, floored: 8.25% of 100.00 is 8.25."""
    return net_minor * bp // _BP_PER_UNIT


def tax_from_gross(gross_minor: int, bp: int) -> tuple[int, int]:
    """Split a tax-inclusive gross into ``(net, tax)``, floored.

    The tax is ``floor(gross × bp / (10000 + bp))`` and the net is whatever is
    left, so ``net + tax == gross`` exactly.
    """
    if bp == 0:
        return gross_minor, 0
    tax = gross_minor * bp // (_BP_PER_UNIT + bp)
    return gross_minor - tax, tax


class AmbiguousTaxRate(RuntimeError):
    """More than one rate matches the scope. Pass a label (e.g. '20%')."""


async def find_rate(
    db: AsyncSession,
    *,
    country: str,
    state: str | None = None,
    locality: str | None = None,
    label: str | None = None,
) -> TaxJurisdiction | None:
    """The most specific rate row for a place, or ``None``.

    The scopes are tried from narrowest to widest — ``(country, state,
    locality)`` then ``(country, state, NULL)`` then ``(country, NULL, NULL)``
    — and each is matched with ``IS NULL``, the same "no state is a value"
    rule the ``ux_tax_jurisdictions_scope`` index applies through ``COALESCE``.
    A country with no country-level row therefore yields ``None`` rather than
    a neighbouring state's rate. A missing rate is never an error.
    """
    code = country.strip().upper()
    if not code:
        return None
    state_code = state.strip().upper() if state else None
    locality_name = locality.strip() if locality else None

    scopes: list[tuple[str | None, str | None]] = []
    if state_code and locality_name:
        scopes.append((state_code, locality_name))
    if state_code:
        scopes.append((state_code, None))
    if locality_name and not state_code:
        scopes.append((None, locality_name))
    scopes.append((None, None))

    for scope_state, scope_locality in scopes:
        stmt = select(TaxJurisdiction).where(TaxJurisdiction.country == code)
        stmt = stmt.where(
            TaxJurisdiction.state.is_(None)
            if scope_state is None
            else TaxJurisdiction.state == scope_state
        )
        stmt = stmt.where(
            TaxJurisdiction.locality.is_(None)
            if scope_locality is None
            else TaxJurisdiction.locality == scope_locality
        )
        if label is not None:
            stmt = stmt.where(TaxJurisdiction.label == label)
        result = await db.execute(stmt)
        rows = list(result.scalars().all())
        if len(rows) > 1:
            # A jurisdiction HAS several rates (UK 20/5/0/exempt). Picking one
            # would be a guess; the caller must say which.
            raise AmbiguousTaxRate(
                f"{len(rows)} rates match {code}/{scope_state or '-'}/"
                f"{scope_locality or '-'}; pass label="
            )
        row = rows[0] if rows else None
        if row is not None:
            return row
    return None


def uk_label_to_bp(label: str | None) -> int | None:
    """Basis points for a UK VAT label, or ``None`` for an unrecognised one.

    ``None`` means "this label is not a rate" — including a missing label —
    so a caller migrating from the four-key map can tell ``'0%'`` (0 bp, a real
    zero rate) from ``'19%'`` (unknown, do not silently charge nothing).
    """
    return UK_LABEL_BP.get(label) if label is not None else None
