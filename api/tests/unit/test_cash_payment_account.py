"""Regression for cash accounts as payment accounts.

The shipped charts have no Cash type: a cash account such as 1020 Cash on
Hand is Asset (CurrentAsset). A cash purchase must post against it; trade
debtors (also CurrentAsset) must not be accepted as a payment account; a bank
transfer must still require a Bank account.
"""

from __future__ import annotations

import pytest

from src.constructors import CONSTRUCTORS, ConstructorError, resolve_from_coa
from src.constructors.facts import parse_facts


def _codes():
    return resolve_from_coa(
        [
            {
                "code": "1020",
                "name": "Cash on Hand",
                "category": "Asset",
                "type": "CurrentAsset",
            },
            {
                "code": "1100",
                "name": "Trade Debtors",
                "category": "Asset",
                "type": "CurrentAsset",
            },
            {
                "code": "1000",
                "name": "Bank",
                "category": "Asset",
                "type": "Bank",
            },
            {
                "code": "5000",
                "name": "Office Supplies",
                "category": "Expense",
                "type": "Expense",
            },
        ]
    )


def test_card_purchase_accepts_a_named_cash_payment_account() -> None:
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

    entry = CONSTRUCTORS["card-purchase"](facts, _codes())

    credits = [leg for leg in entry.legs if leg.credit_amount]
    assert len(credits) == 1
    assert (credits[0].account, credits[0].account_class) == (
        "1020",
        "Asset (CurrentAsset)",
    )
    assert credits[0].credit_amount == 2000
    assert entry.derived["gross_pence"] == 2000


def test_card_purchase_rejects_trade_debtors_as_a_payment_account() -> None:
    facts = parse_facts(
        "card-purchase",
        {
            "purchase_date": "2026-12-01",
            "bank_account_code": "1100",
            "account_code": "5000",
            "net_pence": 2000,
        },
    )

    with pytest.raises(ConstructorError, match="not a bank or cash account"):
        CONSTRUCTORS["card-purchase"](facts, _codes())


def test_bank_transfer_still_requires_bank_accounts() -> None:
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
        CONSTRUCTORS["bank-transfer"](facts, _codes())
