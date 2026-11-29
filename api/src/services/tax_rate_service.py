"""Tax rate arithmetic in integer basis points, and jurisdiction lookup.

The UK VAT engine keeps its own four-label map (``20%``, ``5%``, ``0%``,
``exempt``) — see :mod:`src.services.vat_math`. That map cannot express 8.25%,
which a US state + local blended rate needs, so this module is the general
one:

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
