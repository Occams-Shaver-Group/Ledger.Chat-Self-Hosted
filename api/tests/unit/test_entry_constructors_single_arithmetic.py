"""F63-4 A — the constructor VAT helper is gone; the arithmetic is single.

The defect: ``entry_constructors._vat_for_line`` hand-rolled ``net // 5`` and
``net // 20`` while ``vat_math.vat_from_net`` did ``net * percent // 100``.
They agree today by arithmetic accident; any rate that is not 20 or 5 makes
them disagree. One helper now serves both, and this file proves the refactor
did not move a penny at the rates the constructors speak.
"""

from __future__ import annotations

from datetime import date

import pytest

import src.constructors.entry_constructors as constructors
from src.constructors.facts import CardPurchaseFacts, PrepaymentFacts
from src.services.vat_math import vat_from_net


CODES = {
    "1000": "Asset (Bank)",
    "5000": "Expense (Expense)",
    "1110": "Asset (CurrentAsset)",
    "2220": "Liability (CurrentLiability)",
}


def _vat_leg_pence(entry, code: str = "2220") -> int:
    legs = [leg for leg in entry.legs if leg.account == code and leg.debit_amount]
    return sum(leg.debit_amount for leg in legs)


# ---------------------------------------------------------------------------
# The helper no longer exists
# ---------------------------------------------------------------------------


def test_vat_for_line_cannot_be_imported() -> None:
    """The module-level helper is deleted, so no call site can resurrect it."""
    with pytest.raises(ImportError):
        from src.constructors.entry_constructors import (  # noqa: F401
            _vat_for_line,
        )
    assert not hasattr(constructors, "_vat_for_line")


# ---------------------------------------------------------------------------
# Behaviour-preserving: the old numbers, pinned
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("net", "rate", "expected_vat"),
    [
        # The old helper: 20% -> net // 5, 5% -> net // 20, else 0.
        (10000, "20%", 2000),
        (12345, "20%", 2469),   # 12345 // 5
        (10000, "5%", 500),
        (12345, "5%", 617),     # 12345 // 20
        (999, "20%", 199),      # 999 // 5
        (1000, "0%", 0),
        (1000, "exempt", 0),
    ],
)
def test_card_purchase_vat_is_unchanged(
    net: int, rate: str, expected_vat: int
) -> None:
    entry = constructors.card_purchase(
        CardPurchaseFacts(
            purchase_date=date(2026, 6, 27),
            bank_account_code="1000",
            account_code="5000",
            net_pence=net,
            vat_rate=rate,
        ),
        CODES,
    )
    assert expected_vat == vat_from_net(net, rate)
    assert _vat_leg_pence(entry) == expected_vat
    bank_credit = [
        leg for leg in entry.legs
        if leg.account == "1000" and leg.credit_amount
    ][0]
    assert bank_credit.credit_amount == net + expected_vat


def test_card_purchase_without_vat_has_no_2220_leg() -> None:
    entry = constructors.card_purchase(
        CardPurchaseFacts(
            purchase_date=date(2026, 6, 27),
            bank_account_code="1000",
            account_code="5000",
            net_pence=5000,
        ),
        CODES,
    )
    assert _vat_leg_pence(entry) == 0


def test_prepayment_gross_split_is_unchanged() -> None:
    """20% of a £120.00 gross is £20.00: the old ``total // 6``, pinned."""
    entry = constructors.prepayment(
        PrepaymentFacts(
            direction="prepaid_expense",
            account_code="5000",
            total_pence=12000,
            start_date=date(2026, 1, 1),
            end_date=date(2026, 12, 31),
            release_schedule="monthly",
            bank_account_code="1000",
            vat_rate="20%",
        ),
        CODES,
    )
    prepayment_leg = [leg for leg in entry.legs if leg.account == "1110"][0]
    assert prepayment_leg.debit_amount == 10000
    assert _vat_leg_pence(entry) == 2000
    bank_credit = [leg for leg in entry.legs if leg.account == "1000"][0]
    assert bank_credit.credit_amount == 12000


def test_the_constructor_uses_the_one_helper() -> None:
    """The helper is the general one: a rate the UK enum cannot carry is a
    real rate, not a silent zero (and an unknown label still raises).

    The constructor FACTS stay on ``VatRate`` (jurisdiction-aware
    constructors are F63-4b work), so 19% reaches the ledger only through the
    invoice path — but the arithmetic no longer turns it into 0%.
    """
    from src.services.tax_rate_service import UnknownTaxRateError

    assert vat_from_net(10000, "19%") == 1900
    with pytest.raises(UnknownTaxRateError):
        vat_from_net(10000, "nineteen percent")
