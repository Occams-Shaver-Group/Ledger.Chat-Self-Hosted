"""The payout constructor: a marketplace settlement as one balanced entry.

Written because the coverage investigation (``docs/investigation/FORMANCE-COVERAGE.md``
§4 F5/F7/F8) found that a payout -- gross sales less fees less refunds, arriving
as one bank credit -- could not be expressed at all. It is the single most
common ecommerce event and the correctors did not cover it.

The properties tested here are the ones that would cost real money if wrong:
the entry balances, the components are all present, refunds are contra-revenue
rather than an expense, and the net is derived so it cannot disagree with its
own parts.
"""

from __future__ import annotations

from datetime import date

import pytest

from src.constructors import CONSTRUCTORS, ConstructorError, construct
from src.constructors.facts import PayoutFacts

CODES = {
    "1000": "Asset (Bank)",
    "1210": "Asset (CurrentAsset)",
    "4000": "Revenue (Revenue)",
    "4900": "Revenue (Revenue)",
    "5000": "Expense (Expense)",
    "2210": "Liability (CurrentLiability)",
}


def _facts(**overrides: object) -> PayoutFacts:
    base: dict[str, object] = {
        "platform": "shopify",
        "payout_date": date(2026, 12, 1),
        "gross_pence": 100_000,
        "fees_pence": 2_900,
        "refunds_pence": 5_000,
        "vat_pence": 16_667,
        "bank_account_code": "1000",
        "revenue_account_code": "4000",
        "fees_account_code": "5000",
        "refunds_account_code": "4900",
    }
    base.update(overrides)
    return PayoutFacts(**base)  # type: ignore[arg-type]


def test_the_entry_balances() -> None:
    entry = construct("payout", _facts(), CODES)
    debits = sum(leg.debit_amount for leg in entry.legs)
    credits = sum(leg.credit_amount for leg in entry.legs)
    assert debits == credits == 100_000


def test_net_is_derived_and_never_supplied() -> None:
    """A payout whose parts do not add up is an error, not a rounding gap."""
    assert _facts().net_pence == 100_000 - 2_900 - 5_000
    assert "net_pence" not in PayoutFacts.model_fields


def test_the_components_are_all_present_as_separate_legs() -> None:
    entry = construct("payout", _facts(), CODES)
    debits = {leg.account: leg.debit_amount for leg in entry.legs if leg.debit_amount}
    credits = {leg.account: leg.credit_amount for leg in entry.legs if leg.credit_amount}

    assert debits == {"1000": 92_100, "5000": 2_900, "4900": 5_000}
    # Revenue is gross less tax; tax is its own liability leg.
    assert credits == {"4000": 83_333, "2210": 16_667}


def test_refunds_are_contra_revenue_not_an_expense() -> None:
    """Posting refunds as an expense inflates revenue AND costs, and misstates
    gross margin -- the number an ecommerce operator actually watches."""
    entry = construct("payout", _facts(), CODES)
    refunds_leg = next(leg for leg in entry.legs if leg.account == "4900")
    assert refunds_leg.debit_amount == 5_000
    assert refunds_leg.debit_amount and not refunds_leg.credit_amount
    assert any("contra-revenue" in check for check in entry.checks)


def test_a_payout_without_fees_or_refunds_still_balances() -> None:
    entry = construct("payout", _facts(fees_pence=0, refunds_pence=0), CODES)
    debits = sum(leg.debit_amount for leg in entry.legs)
    assert debits == sum(leg.credit_amount for leg in entry.legs)
    assert [leg.account for leg in entry.legs] == ["1000", "4000", "2210"]


def test_a_vat_free_payout_has_no_tax_leg() -> None:
    entry = construct("payout", _facts(vat_pence=0), CODES)
    assert [leg.account for leg in entry.legs] == ["1000", "5000", "4900", "4000"]
    debits = sum(leg.debit_amount for leg in entry.legs)
    assert debits == sum(leg.credit_amount for leg in entry.legs) == 100_000


def test_the_clearing_convention_is_just_an_account_code() -> None:
    """Naming a clearing account is how settlement lag is modelled -- no flag."""
    entry = construct("payout", _facts(bank_account_code="1210"), CODES)
    assert entry.legs[0].account == "1210"
    assert entry.legs[0].debit_amount == 92_100


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"gross_pence": 0}, "gross_pence must be > 0"),
        ({"fees_pence": -1}, "cannot be negative"),
        ({"refunds_pence": -1}, "cannot be negative"),
        ({"vat_pence": -1}, "vat_pence"),
        ({"vat_pence": 100_000}, "vat_pence"),
        ({"fees_pence": 100_000}, "must be less than gross"),
        ({"fees_pence": 60_000, "refunds_pence": 40_000}, "must be less than gross"),
    ],
)
def test_impossible_payouts_are_refused(overrides: dict, message: str) -> None:
    with pytest.raises(ConstructorError, match=message):
        construct("payout", _facts(**overrides), CODES)


def test_refunds_must_be_a_revenue_account() -> None:
    """A contra-revenue leg pointed at an Expense account is a bookkeeping error."""
    codes = {**CODES, "4900": "Expense (Expense)"}
    with pytest.raises(ConstructorError):
        construct("payout", _facts(), codes)


def test_the_payout_is_in_the_registry() -> None:
    assert CONSTRUCTORS["payout"] is not None


def test_the_payout_survives_the_formance_encoding() -> None:
    """The entry must survive the encoding step, not just the leg check.

    F3: the payout declares its settlement account as the mirror's hub, so
    every other leg is ONE flow against it — the gross arrives (two credits
    into the hub) and the fees and refunds leave it (two debits out). The
    old assertion that the postings sum to the gross only held while greedy
    pairing split one credit across two debits; a hub records both sides of
    every leg, so the two directions are counted separately here.
    """
    entry = construct("payout", _facts(), CODES)
    postings = entry.formance_postings
    assert entry.hub_account_code == "1000"
    assert postings
    assert {p["asset"] for p in postings} == {"GBP/2"}

    def pence(posting: dict) -> int:
        return int(round(float(posting["amount"]) * 100))

    into_hub = sum(pence(p) for p in postings if p["destination"] == "1000")
    out_of_hub = sum(pence(p) for p in postings if p["source"] == "1000")
    assert into_hub == 100_000              # the gross arrived
    assert out_of_hub == 2_900 + 5_000      # fees + refunds left
    assert into_hub - out_of_hub == 92_100  # what the bank actually kept

    # One flow per non-hub leg: no leg is split, and no account appears on
    # both sides of the same movement (a posting to itself would be a no-op).
    assert len(postings) == len(entry.legs) - 1
    assert all(p["source"] != p["destination"] for p in postings)
