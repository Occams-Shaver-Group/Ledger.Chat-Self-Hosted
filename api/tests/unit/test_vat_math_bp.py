"""F63-4 A — one arithmetic, in integer basis points.

The defect this pins: ``vat_math.rate_percent`` returned 0 for anything not in
``{"20%", "5%", "0%", "exempt"}``, so a European 19% or an American 8.25%
typed into a line booked NO tax, quietly. The helper is now loud, and every
amount is derived from integer basis points.
"""

from __future__ import annotations

import pytest

import src.services.vat_math as vat_math
from src.services.tax_jurisdiction_seed import SEED
from src.services.tax_rate_service import (
    UnknownTaxRateError,
    parse_rate_label,
    tax_from_gross,
)
from src.services.vat_math import (
    rate_bp,
    vat_from_gross,
    vat_from_gross_bp,
    vat_from_net,
    vat_from_net_bp,
)

#: Every seeded rate (14 rows), plus the two the contract names for 2300/1900.
SEEDED_BP = sorted({row["rate_bp"] for row in SEED})
EXTRA_BP = (1900, 2300)


# ---------------------------------------------------------------------------
# The two-days-old bug is gone
# ---------------------------------------------------------------------------


def test_eight_point_two_five_percent_books_eight_twenty_five() -> None:
    """8.25% of £100.00 is £8.25 — not zero, which is what the old map did."""
    assert vat_from_net(10000, "8.25%") == 825


def test_nineteen_percent_books_nineteen_hundred() -> None:
    """A German 19% line books 19%, not zero."""
    assert vat_from_net(10000, "19%") == 1900


def test_the_old_four_key_map_is_gone() -> None:
    """``RATE_PERCENT`` and ``rate_percent`` no longer exist — one arithmetic."""
    assert not hasattr(vat_math, "RATE_PERCENT")
    assert not hasattr(vat_math, "rate_percent")


# ---------------------------------------------------------------------------
# The floor convention
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("net", "label", "expected"),
    [
        (1, "8.25%", 0),       # 0.0825 floors to 0
        (121, "8.25%", 9),     # 9.9825 floors to 9
        (10000, "20%", 2000),
        (12345, "20%", 2469),  # 2469.0
        (12345, "5%", 617),    # 617.25 floors to 617
        (0, "20%", 0),
        (999, "19%", 189),     # 189.81 floors to 189
    ],
)
def test_floor_at_the_boundary(net: int, label: str, expected: int) -> None:
    assert vat_from_net(net, label) == expected


def test_no_tax_is_a_stated_absence() -> None:
    """``None``/``''`` mean "no tax" and stay 0 — a fact, not a guess."""
    assert vat_from_net(10000, None) == 0
    assert vat_from_net(10000, "") == 0
    assert vat_from_gross(10000, None) == (10000, 0)
    assert rate_bp(None) == 0


# ---------------------------------------------------------------------------
# Unknown labels raise — loudly, with the label in the message
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "label", ["19", "twenty", "8.256%", "8.25", "%", " 20 %", "EXEMPT!"]
)
def test_unknown_labels_raise_with_the_label(label: str) -> None:
    with pytest.raises(UnknownTaxRateError) as exc_info:
        rate_bp(label)
    assert repr(label) in str(exc_info.value)


def test_unknown_tax_rate_error_is_a_value_error() -> None:
    assert issubclass(UnknownTaxRateError, ValueError)


# ---------------------------------------------------------------------------
# round trips over every seeded rate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bp", SEEDED_BP + list(EXTRA_BP))
def test_net_gross_split_round_trip(bp: int) -> None:
    """net → gross → (net, tax) returns the same pence for every seeded rate.

    This is the direction the code relies on (a net-priced line, then a
    gross-priced one must agree), and it is exact: ``net + vat == gross`` and
    the split is the floor at the boundary. The reverse direction
    (gross → tax → net → tax) can differ by one penny for rates above 20%
    because a pure floor-grossing rule cannot be its own inverse for every
    gross amount; the F63-2 cases are pinned explicitly below.
    """
    label = f"{bp / 100:g}%" if bp % 100 == 0 else f"{bp // 100}.{bp % 100:02d}%"
    for net in (1, 7, 121, 999, 10000, 12345, 1_000_000):
        tax = vat_from_net_bp(net, bp)
        gross = net + tax
        assert vat_from_gross_bp(gross, bp) == (net, tax)
        assert vat_from_gross(gross, label) == (net, tax)
        assert net + tax == gross  # states the invariant, never a float


@pytest.mark.parametrize(
    ("gross", "label", "expected"),
    [
        (12000, "20%", (10000, 2000)),
        (121, "8.25%", (112, 9)),
        (1, "8.25%", (1, 0)),
        (10500, "5%", (10000, 500)),
        (10000, "0%", (10000, 0)),
        (10000, "exempt", (10000, 0)),
        (11900, "19%", (10000, 1900)),
    ],
)
def test_gross_split_pins(
    gross: int, label: str, expected: tuple[int, int]
) -> None:
    assert vat_from_gross(gross, label) == expected


def test_bp_helpers_agree_with_the_label_helpers() -> None:
    assert vat_from_net_bp(10000, 825) == vat_from_net(10000, "8.25%")
    assert vat_from_gross_bp(10825, 825) == tax_from_gross(10825, 825)


# ---------------------------------------------------------------------------
# Labels → basis points
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "bp"),
    [
        ("20%", 2000),
        ("5%", 500),
        ("0%", 0),
        ("exempt", 0),
        ("8.25%", 825),
        ("19%", 1900),
        ("0.5%", 50),
        ("8.2%", 820),
        ("100%", 10000),
    ],
)
def test_parse_rate_label(label: str, bp: int) -> None:
    assert parse_rate_label(label) == bp
