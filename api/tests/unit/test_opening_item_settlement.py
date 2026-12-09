"""P0 settlement — direction and guard rules that need no database.

The service's side selection and lifecycle guards are pure functions on
purpose: the four cash directions and every refusal can be proved here,
while the real-Postgres file proves the journal, the balance change and the
idempotent replay.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from pydantic import ValidationError

from src.services.opening_item_service import OpeningItemError, OpeningItemService
from src.validators.migration import OpeningItemSettleRequest

BANK = uuid.uuid4()
CONTROL = uuid.uuid4()


def _legs(kind: str, amount: int = 1_000):
    return OpeningItemService.settlement_postings(
        kind,
        amount,
        bank_account_id=BANK,
        control_account_id=CONTROL,
    )


def _sides(kind: str, amount: int = 1_000) -> set[tuple[uuid.UUID, int, int]]:
    return {
        (leg.account_id, leg.debit_amount, leg.credit_amount)
        for leg in _legs(kind, amount)
    }


# ---------------------------------------------------------------------------
# Directions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        # Receipt against an AR invoice: money in, debtor cleared.
        ("ar_invoice", {(BANK, 1_000, 0), (CONTROL, 0, 1_000)}),
        # Refund paid on an AR credit: money out, the credit cleared.
        ("ar_credit", {(CONTROL, 1_000, 0), (BANK, 0, 1_000)}),
        # Payment of an AP bill: money out, creditor cleared.
        ("ap_bill", {(CONTROL, 1_000, 0), (BANK, 0, 1_000)}),
        # Refund received on an AP credit: money in, the credit cleared.
        ("ap_credit", {(BANK, 1_000, 0), (CONTROL, 0, 1_000)}),
    ],
)
def test_settlement_directions_are_the_mirror_of_the_opening_journal(
    kind: str, expected: set[tuple[uuid.UUID, int, int]]
) -> None:
    legs = _legs(kind)

    assert _sides(kind) == expected
    # Two legs, one positive side each, and they balance to the penny.
    assert len(legs) == 2
    for leg in legs:
        assert (leg.debit_amount > 0) != (leg.credit_amount > 0)
    assert sum(leg.debit_amount for leg in legs) == 1_000
    assert sum(leg.credit_amount for leg in legs) == 1_000


@pytest.mark.parametrize("kind", ["bank_withdrawal", "bank_deposit"])
def test_bank_items_are_refused_by_the_direction_rule(kind: str) -> None:
    with pytest.raises(OpeningItemError) as exc:
        _legs(kind)

    assert exc.value.error_type == "bank_item_not_settleable"
    assert exc.value.status_code == 422
    assert "reconciliation" in exc.value.message


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(OpeningItemError) as exc:
        _legs("retained_earnings")

    assert exc.value.error_type == "invalid_kind"


@pytest.mark.parametrize("amount", [0, -1, -500])
def test_a_non_positive_settlement_amount_is_refused(amount: int) -> None:
    with pytest.raises(OpeningItemError) as exc:
        _legs("ar_invoice", amount)

    assert exc.value.error_type == "invalid_amount"


def test_the_direction_rule_needs_both_accounts() -> None:
    with pytest.raises(OpeningItemError) as exc:
        OpeningItemService.settlement_postings(
            "ar_invoice", 100, bank_account_id=None, control_account_id=CONTROL
        )
    assert exc.value.error_type == "account_missing"

    with pytest.raises(OpeningItemError) as exc:
        OpeningItemService.settlement_postings(
            "ar_invoice", 100, bank_account_id=BANK, control_account_id=None
        )
    assert exc.value.error_type == "account_missing"


# ---------------------------------------------------------------------------
# Lifecycle guards
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind", ["ar_invoice", "ar_credit", "ap_bill", "ap_credit"]
)
def test_an_open_ar_ap_item_in_a_posted_batch_may_settle(kind: str) -> None:
    OpeningItemService.validate_settlement_target(kind, "open", "posted")


def test_an_unposted_batch_is_refused_first() -> None:
    with pytest.raises(OpeningItemError) as exc:
        OpeningItemService.validate_settlement_target(
            "ar_invoice", "settled", "staged"
        )

    assert exc.value.error_type == "batch_not_posted"
    assert exc.value.status_code == 409


@pytest.mark.parametrize("status", ["settled", "void"])
def test_an_item_that_is_no_longer_open_is_refused(status: str) -> None:
    with pytest.raises(OpeningItemError) as exc:
        OpeningItemService.validate_settlement_target(
            "ap_bill", status, "posted"
        )

    assert exc.value.error_type == "item_not_open"
    assert exc.value.status_code == 409


@pytest.mark.parametrize("kind", ["bank_withdrawal", "bank_deposit"])
def test_a_bank_item_is_refused_even_in_a_posted_batch(kind: str) -> None:
    with pytest.raises(OpeningItemError) as exc:
        OpeningItemService.validate_settlement_target(kind, "open", "posted")

    assert exc.value.error_type == "bank_item_not_settleable"


def test_an_unknown_kind_is_refused_by_the_guard() -> None:
    with pytest.raises(OpeningItemError) as exc:
        OpeningItemService.validate_settlement_target("nonsense", "open", "posted")

    assert exc.value.error_type == "invalid_kind"


# ---------------------------------------------------------------------------
# Request schema
# ---------------------------------------------------------------------------


def _request(**overrides) -> OpeningItemSettleRequest:
    values = {
        "bank_account_id": str(uuid.uuid4()),
        "amount_minor": 12_345,
        "settled_on": "2026-07-15",
        "idempotency_key": str(uuid.uuid4()),
        "reference": "REC-001",
    }
    values.update(overrides)
    return OpeningItemSettleRequest(**values)


def test_a_valid_request_parses_dates_uuids_and_base_pence() -> None:
    request = _request()

    assert isinstance(request.bank_account_id, uuid.UUID)
    assert isinstance(request.idempotency_key, uuid.UUID)
    assert request.amount_minor == 12_345
    assert request.settled_on == date(2026, 7, 15)
    assert request.reference == "REC-001"


@pytest.mark.parametrize("amount", [0, -1])
def test_the_schema_refuses_a_non_positive_amount(amount: int) -> None:
    with pytest.raises(ValidationError):
        _request(amount_minor=amount)


def test_the_schema_requires_the_idempotency_key() -> None:
    values = {
        "bank_account_id": str(uuid.uuid4()),
        "amount_minor": 100,
        "settled_on": "2026-07-15",
    }
    with pytest.raises(ValidationError):
        OpeningItemSettleRequest(**values)


def test_the_reference_is_optional_stripped_and_bounded() -> None:
    assert _request(reference="   ").reference is None
    assert _request(reference="  REC-9 ").reference == "REC-9"
    with pytest.raises(ValidationError):
        _request(reference="x" * 65)
