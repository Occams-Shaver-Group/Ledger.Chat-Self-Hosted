"""One integer convention for VAT arithmetic.

Every path that computes VAT uses these helpers, so a line produces the same
pence whether it is entered as net or as gross:

* ``vat_from_net``   — floor(net × rate / 100)
* ``vat_from_gross`` — floor(gross × rate / (100 + rate)); net is the rest

Rounding is always DOWN at the boundary (never banker's rounding), and the
invariant ``net + vat == gross`` holds exactly.
"""

from __future__ import annotations

RATE_PERCENT: dict[str, int] = {"20%": 20, "5%": 5, "0%": 0, "exempt": 0}


def rate_percent(vat_rate: str | None) -> int:
    """Percent for a rate label; unknown labels are treated as 0%."""
    return RATE_PERCENT.get(vat_rate or "", 0)


def vat_from_net(net_pence: int, vat_rate: str | None) -> int:
    """VAT on a net amount, floored to the penny."""
    return net_pence * rate_percent(vat_rate) // 100


def vat_from_gross(gross_pence: int, vat_rate: str | None) -> tuple[int, int]:
    """Split a VAT-inclusive gross into (net, vat), floored to the penny."""
    percent = rate_percent(vat_rate)
    if percent == 0:
        return gross_pence, 0
    vat = gross_pence * percent // (100 + percent)
    return gross_pence - vat, vat
