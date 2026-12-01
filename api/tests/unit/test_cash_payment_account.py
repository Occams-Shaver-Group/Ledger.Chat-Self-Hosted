"""Regression for cash accounts as payment accounts.

The shipped charts have no Cash type: a cash account such as 1020 Cash on
Hand is Asset (CurrentAsset). A cash purchase must post against it; a bank
transfer must still require a Bank account.
"""

from __future__ import annotations

import pytest

from src.constructors import CONSTRUCTORS, ConstructorError
from src.constructors.facts import parse_facts


def test_card_purchase_accepts_a_cash_payment_account() -> None:
    codes = {"1020": "Asset (CurrentAsset)", "5000": "Expense (Expense)"}
    facts = parse_facts(
        "card-purchase",
        {
            "purchase_date": "2026-12-01",
            "bank_account_code": "1020",
            "account_code": "5000",
            "net_pence": 2000,
            "description": "Toilet paper",
        },
    )

    entry = CONSTRUCTORS["card-purchase"](facts, codes)

    credits = [leg for leg in entry.legs if leg.credit_amount]
    assert len(credits) == 1
    assert (credits[0].account, credits[0].account_class) == (
        "1020",
        "Asset (CurrentAsset)",
    )
    assert credits[0].credit_amount == 2000
    assert entry.derived["gross_pence"] == 2000


def test_bank_transfer_still_requires_bank_accounts() -> None:
    codes = {"1020": "Asset (CurrentAsset)", "1000": "Asset (Bank)"}
    facts = parse_facts(
        "bank-transfer",
        {
            "transfer_date": "2026-12-01",
            "source_account_code": "1020",
            "destination_account_code": "1000",
            "amount_pence": 1000,
        },
    )

    with pytest.raises(ConstructorError):
        CONSTRUCTORS["bank-transfer"](facts, codes)
