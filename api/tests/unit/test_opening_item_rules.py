"""Pure posting rules for Mode A opening items (Contract F-MA-01).

No database: these tests pin the two-leg journal each kind must produce and
the Decimal FX arithmetic.  The real schema and the transaction service are
exercised in ``tests/integration/test_opening_items_pg.py``.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.opening_item_service import OpeningItemError, OpeningItemService

AR = uuid.uuid4()
AP = uuid.uuid4()
CLEARING = uuid.uuid4()
BANK = uuid.uuid4()

ACCOUNTS = {
    "ar": AR,
    "ap": AP,
    "clearing": CLEARING,
    "bank": BANK,
}


def _legs(kind: str, amount: int = 12_345):
    return OpeningItemService.postings_for(
        kind,
        amount,
        ar_account_id=AR,
        ap_account_id=AP,
        clearing_account_id=CLEARING,
        bank_account_id=BANK,
    )


# ---------------------------------------------------------------------------
# postings_for — all six kinds
# ---------------------------------------------------------------------------


# kind -> (debit account role, credit account role)
EXPECTED_SIDES = {
    "ar_invoice": ("ar", "clearing"),
    "ar_credit": ("clearing", "ar"),
    "ap_bill": ("clearing", "ap"),
    "ap_credit": ("ap", "clearing"),
    "bank_withdrawal": ("clearing", "bank"),
    "bank_deposit": ("bank", "clearing"),
}


@pytest.mark.parametrize("kind", sorted(EXPECTED_SIDES))
def test_each_kind_posts_two_balanced_legs_on_the_right_sides(kind: str) -> None:
    amount = 12_345
    legs = _legs(kind, amount)

    assert len(legs) == 2
    assert sum(leg.debit_amount for leg in legs) == amount
    assert sum(leg.credit_amount for leg in legs) == amount
    assert sum(leg.debit_amount for leg in legs) == sum(
        leg.credit_amount for leg in legs
    )

    debit_role, credit_role = EXPECTED_SIDES[kind]
    debit_leg, credit_leg = legs

    assert debit_leg.account_id == ACCOUNTS[debit_role]
    assert debit_leg.debit_amount == amount
    assert debit_leg.credit_amount == 0

    assert credit_leg.account_id == ACCOUNTS[credit_role]
    assert credit_leg.credit_amount == amount
    assert credit_leg.debit_amount == 0


@pytest.mark.parametrize("kind", sorted(EXPECTED_SIDES))
def test_every_kind_uses_only_the_clearing_and_its_own_control(
    kind: str,
) -> None:
    """No Revenue/Expense/VAT account can appear: only these four exist."""
    account_ids = {leg.account_id for leg in _legs(kind)}
    allowed = set(ACCOUNTS.values())
    assert account_ids <= allowed
    assert CLEARING in account_ids
    assert len(account_ids) == 2


def test_unused_account_arguments_may_be_omitted() -> None:
    legs = OpeningItemService.postings_for(
        "ar_invoice",
        500,
        ar_account_id=AR,
        clearing_account_id=CLEARING,
    )
    assert [leg.account_id for leg in legs] == [AR, CLEARING]


def test_a_missing_required_account_is_refused() -> None:
    with pytest.raises(OpeningItemError) as raised:
        OpeningItemService.postings_for(
            "bank_deposit",
            500,
            clearing_account_id=CLEARING,
        )
    assert raised.value.error_type == "account_missing"


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(OpeningItemError) as raised:
        _legs("ar_invoice_vat", 500)
    assert raised.value.error_type == "invalid_kind"


@pytest.mark.parametrize("amount", [0, -1])
def test_a_non_positive_amount_is_refused(amount: int) -> None:
    with pytest.raises(OpeningItemError) as raised:
        _legs("ar_invoice", amount)
    assert raised.value.error_type == "invalid_amount"


# ---------------------------------------------------------------------------
# base_amount — Decimal FX, never floats
# ---------------------------------------------------------------------------


def test_same_currency_needs_no_rate() -> None:
    assert OpeningItemService.base_amount(10_000, "GBP", "GBP", None) == (
        10_000,
        None,
    )


def test_same_currency_accepts_an_explicit_rate_of_one() -> None:
    assert OpeningItemService.base_amount(10_000, "gbp", "GBP", "1") == (
        10_000,
        None,
    )
    assert OpeningItemService.base_amount(
        10_000, "GBP", "GBP", Decimal("1.0")
    ) == (10_000, None)


def test_same_currency_refuses_a_rate_that_would_restate_it() -> None:
    with pytest.raises(OpeningItemError) as raised:
        OpeningItemService.base_amount(10_000, "GBP", "GBP", "0.85")
    assert raised.value.error_type == "exchange_rate_invalid"


def test_foreign_currency_uses_the_given_rate() -> None:
    base, rate_e8 = OpeningItemService.base_amount(
        10_000, "EUR", "GBP", "0.85"
    )
    assert base == 8_500
    assert rate_e8 == 85_000_000


def test_foreign_currency_rounds_half_up_to_the_penny() -> None:
    # 101 × 0.85 = 85.85 -> 86
    assert OpeningItemService.base_amount(
        101, "EUR", "GBP", "0.85"
    ) == (86, 85_000_000)
    # 5 × 0.5 = 2.5 -> 3 (ROUND_HALF_UP, not banker's rounding)
    assert OpeningItemService.base_amount(
        5, "EUR", "GBP", "0.5"
    ) == (3, 50_000_000)
    # 3 × 0.5 = 1.5 -> 2
    assert OpeningItemService.base_amount(
        3, "EUR", "GBP", "0.5"
    ) == (2, 50_000_000)


def test_foreign_currency_without_a_rate_is_refused() -> None:
    with pytest.raises(OpeningItemError) as raised:
        OpeningItemService.base_amount(10_000, "EUR", "GBP", None)
    assert raised.value.error_type == "exchange_rate_required"


@pytest.mark.parametrize("rate", ["0", "0.0", "-0.85"])
def test_a_zero_or_negative_rate_is_refused(rate: str) -> None:
    with pytest.raises(OpeningItemError) as raised:
        OpeningItemService.base_amount(10_000, "EUR", "GBP", rate)
    assert raised.value.error_type == "exchange_rate_invalid"


def test_a_non_numeric_rate_is_refused() -> None:
    with pytest.raises(OpeningItemError) as raised:
        OpeningItemService.base_amount(10_000, "EUR", "GBP", "not-a-rate")
    assert raised.value.error_type == "exchange_rate_invalid"


def test_a_rate_that_rounds_the_whole_item_to_zero_is_refused() -> None:
    with pytest.raises(OpeningItemError) as raised:
        OpeningItemService.base_amount(1, "EUR", "GBP", "0.1")
    assert raised.value.error_type == "exchange_rate_invalid"


@pytest.mark.asyncio
async def test_a_contact_from_another_entity_is_refused() -> None:
    contact_id = uuid.uuid4()
    db = AsyncMock()
    db.get.return_value = SimpleNamespace(
        id=contact_id, entity_id=uuid.uuid4()
    )

    with pytest.raises(OpeningItemError) as raised:
        await OpeningItemService._require_contact(
            db, contact_id, uuid.uuid4()
        )

    assert raised.value.error_type == "contact_entity_mismatch"
