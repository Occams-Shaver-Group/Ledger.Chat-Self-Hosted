"""One integer convention for tax arithmetic, in basis points.

Every path that computes VAT or sales tax uses these helpers, so a line
produces the same pence whether it is entered as net or as gross:

* ``vat_from_net``        — floor(net × bp / 10000)
* ``vat_from_gross``      — floor(gross × bp / (10000 + bp)); net is the rest
* ``..._bp`` variants     — the same arithmetic when the rate is already in
  basis points (``invoice_lines.vat_rate_bp``), so text is never re-parsed

The rate is an integer number of basis points — 2000 = 20%, 825 = 8.25%, so
8.25% is expressible and no float decides a penny. Labels are parsed HERE and
only here (:func:`rate_bp`); an unknown label raises
:class:`~src.services.tax_rate_service.UnknownTaxRateError` instead of
silently booking zero tax. ``None``/``""`` mean "no tax" and return 0 — a
stated absence, not a guess.

Rounding is always DOWN at the boundary (never banker's rounding), and the
invariant ``net + vat == gross`` holds exactly.
"""

from __future__ import annotations

from src.services.tax_rate_service import (
    UnknownTaxRateError,
    parse_rate_label,
    tax_from_gross,
    tax_from_net,
)

__all__ = [
    "UnknownTaxRateError",
    "rate_bp",
    "vat_from_gross",
    "vat_from_gross_bp",
    "vat_from_net",
    "vat_from_net_bp",
]


def rate_bp(vat_rate: str | None) -> int:
    """Basis points for a rate label: ``'8.25%' -> 825``; ``None -> 0``.

    ``None`` and ``''`` are a stated "no tax" and stay 0. Any other label that
    is not a percentage (or ``'exempt'``) raises
    :class:`UnknownTaxRateError` — F63-4 defect 1 was the silent zero.
    """
    if not vat_rate:
        return 0
    return parse_rate_label(vat_rate)


def vat_from_net(net_pence: int, vat_rate: str | None) -> int:
    """Tax on a net amount, floored to the penny."""
    return tax_from_net(net_pence, rate_bp(vat_rate))


def vat_from_gross(gross_pence: int, vat_rate: str | None) -> tuple[int, int]:
    """Split a tax-inclusive gross into (net, tax), floored to the penny."""
    return tax_from_gross(gross_pence, rate_bp(vat_rate))


def vat_from_net_bp(net_pence: int, bp: int) -> int:
    """Tax on a net amount at a stored basis-point rate, floored."""
    return tax_from_net(net_pence, bp)


def vat_from_gross_bp(gross_pence: int, bp: int) -> tuple[int, int]:
    """Split a tax-inclusive gross at a stored basis-point rate, floored."""
    return tax_from_gross(gross_pence, bp)
