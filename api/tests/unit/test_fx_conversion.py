"""The fx_conversion constructor: one currency into another, two sends.

Point 5: a journal leg may carry its own asset, so a conversion is a real
double-entry transaction — each asset balances in its own units through ONE
clearing account per asset. The properties tested here are the ones that
would misstate money if wrong: the reply is two balanced sends (never one
cross-asset net), each leg names its own asset, no account carries both, and
the SKILL.md worked example is exactly what the constructor produces.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from src.constructors import (
    CONSTRUCTORS,
    ConstructorError,
    construct,
    resolve_from_coa,
)
from src.constructors.facts import FxConversionFacts

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILL = REPO_ROOT / "skills" / "catalog" / "transactions" / "fx-conversion" / "SKILL.md"
VAT_TEMPLATE = REPO_ROOT / "api" / "src" / "coa_templates" / "uk_limited_company_vat.json"

DRCR_FENCE_RE = re.compile(r"^```dr-cr\s*$(.*?)^```\s*$", re.MULTILINE | re.DOTALL)
JSON_FENCE_RE = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)


def _codes() -> dict[str, str]:
    codes = resolve_from_coa(json.loads(VAT_TEMPLATE.read_text(encoding="utf-8")))
    # 1211 is a client-created clearing account: no shipped template has it.
    codes.update({"1211": "Asset (CurrentAsset)"})
    return codes


def _facts(**overrides: object) -> FxConversionFacts:
    base: dict[str, object] = {
        "from_account_code": "1000",
        "from_clearing_code": "1210",
        "to_account_code": "1010",
        "to_clearing_code": "1211",
        "from_asset": "GBP/2",
        "to_asset": "USD/2",
        "from_amount": 80_000,
        "to_amount": 100_000,
        "reference": "FX-2026-001",
    }
    base.update(overrides)
    return FxConversionFacts(**base)  # type: ignore[arg-type]


def _skill_example() -> tuple[list[tuple[str, str, int]], list[dict]]:
    """The SKILL.md worked example: its dr-cr legs and its Formance fence."""
    text = SKILL.read_text(encoding="utf-8")
    drcr = DRCR_FENCE_RE.search(text)
    assert drcr is not None, "fx-conversion SKILL.md has no dr-cr fence"
    legs: list[tuple[str, str, int]] = []
    for line in drcr.group(1).splitlines():
        line = line.strip()
        if not line:
            continue
        tokens = line.split()
        legs.append((tokens[0], tokens[1], int(tokens[-1])))
    section = re.search(
        r"^## Formance interaction\s*$(.*?)(?=^## |\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert section is not None, "missing Formance interaction section"
    fences = [json.loads(m.group(1)) for m in JSON_FENCE_RE.finditer(section.group(1))]
    assert len(fences) == 1, "the worked example needs exactly one fence"
    return legs, fences[0]


def _per_asset_totals(legs) -> dict[str, tuple[int, int]]:
    totals: dict[str, list[int]] = {}
    for leg in legs:
        asset = leg.asset or "GBP/2"
        totals.setdefault(asset, [0, 0])
        totals[asset][0] += leg.debit_amount
        totals[asset][1] += leg.credit_amount
    return {asset: (values[0], values[1]) for asset, values in totals.items()}


def test_the_entry_balances_within_each_asset() -> None:
    """GBP balances in pence, USD balances in cents — never one global net."""
    entry = construct("fx-conversion", _facts(), _codes())

    assert _per_asset_totals(entry.legs) == {
        "USD/2": (100_000, 100_000),
        "GBP/2": (80_000, 80_000),
    }


def test_the_mirror_is_exactly_two_sends_one_per_asset() -> None:
    entry = construct("fx-conversion", _facts(), _codes())

    assert entry.formance_postings == [
        {
            "source": "1211",
            "destination": "1010",
            "amount": "1000.00",
            "asset": "USD/2",
        },
        {
            "source": "1000",
            "destination": "1210",
            "amount": "800.00",
            "asset": "GBP/2",
        },
    ]


def test_each_leg_carries_its_own_asset() -> None:
    entry = construct("fx-conversion", _facts(), _codes())

    assert {leg.account: leg.asset for leg in entry.legs} == {
        "1010": "USD/2",
        "1211": "USD/2",
        "1210": "GBP/2",
        "1000": "GBP/2",
    }


def test_no_account_carries_both_assets() -> None:
    """One clearing per asset is what keeps every account balance one unit."""
    entry = construct("fx-conversion", _facts(), _codes())

    assert len({leg.account for leg in entry.legs}) == 4


def test_explicit_assets_ignore_the_entity_currency() -> None:
    entry = construct("fx-conversion", _facts(), _codes(), currency="EUR")

    assert [p["asset"] for p in entry.formance_postings] == ["USD/2", "GBP/2"]


def test_worked_example_matches_the_constructor() -> None:
    """The SKILL.md legs AND fence are exactly what the constructor emits."""
    expected_legs, expected_fence = _skill_example()
    entry = CONSTRUCTORS["fx-conversion"](_facts(), _codes())

    actual_legs = [
        (
            "Dr" if leg.debit_amount else "Cr",
            leg.account,
            leg.debit_amount or leg.credit_amount,
        )
        for leg in entry.legs
    ]
    assert actual_legs == expected_legs
    assert entry.formance_postings == expected_fence


@pytest.mark.parametrize(
    "overrides,match",
    [
        ({"to_asset": "GBP/2"}, "needs two assets"),
        ({"from_amount": 0}, "from_amount must be > 0"),
        ({"to_amount": -1}, "to_amount must be > 0"),
        ({"from_clearing_code": "1000"}, "clearing account"),
        ({"to_clearing_code": "1010"}, "clearing account"),
        ({"from_clearing_code": "1010"}, "clearing account"),
        ({"from_clearing_code": "1211"}, "both assets would clear"),
        ({"to_account_code": "1000"}, "same account"),
        ({"from_asset": "gbp/2"}, "is not"),
    ],
)
def test_refusals(overrides: dict, match: str) -> None:
    with pytest.raises(ConstructorError, match=match):
        construct("fx-conversion", _facts(**overrides), _codes())


def test_the_rate_is_implied_by_the_two_amounts() -> None:
    """No rate fact exists: doubling to_amount at the same from_amount is a
    different (and equally valid) conversion, not a rounding correction."""
    entry = construct(
        "fx-conversion", _facts(to_amount=200_000), _codes()
    )

    assert entry.derived == {"from_amount": 80_000, "to_amount": 200_000}
    assert "rate" not in FxConversionFacts.model_fields
