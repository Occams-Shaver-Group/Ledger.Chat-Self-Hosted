"""Contract F-MA-03 — pure validation and key rules for the atomic batch.

The real-Postgres proof lives in
``tests/integration/test_migration_commit_pg.py``. These tests reach the
parts that need no database: the request schemas, the deterministic journal
keys a retry relies on, and the recorded batch shape.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from src.services.migration_batch_service import (
    MigrationBatchService,
    _transaction_key,
)
from src.validators.migration import (
    ApprovalInput,
    CutoverPostingInput,
    CutoverScheduleInput,
    MigrationCommitRequest,
    MigrationRollbackRequest,
    OpeningItemCreate,
    OpeningTBInput,
)

HASH_A = "a" * 64
HASH_B = "b" * 64
T0 = date(2026, 6, 30)


def _postings() -> list[CutoverPostingInput]:
    return [
        CutoverPostingInput(account_code="1200", debit_amount=1000),
        CutoverPostingInput(account_code="3000", credit_amount=1000),
    ]


def _tb() -> OpeningTBInput:
    return OpeningTBInput(
        description="MIG-TB-001", effective_date=T0, postings=_postings()
    )


def _approval() -> ApprovalInput:
    return ApprovalInput(
        name="A. Accountant",
        at=datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc),
        scope="entity + batch hash",
        hash=HASH_A,
    )


def _item() -> OpeningItemCreate:
    return OpeningItemCreate(
        kind="bank_deposit",
        source_system="sage",
        external_id="BANK-0001",
        issue_date=T0,
        currency="GBP",
        amount_minor=10_000,
        bank_account_code="1200",
    )


def _request(**overrides) -> MigrationCommitRequest:
    values = {
        "opening_tb": _tb(),
        "opening_items": [_item()],
        "schedules": [],
        "approval": _approval(),
        "freeze_proof_hash": HASH_B,
        "statement_balances": {"1200": 1_000},
    }
    values.update(overrides)
    return MigrationCommitRequest(**values)


# ---------------------------------------------------------------------------
# Journal validation
# ---------------------------------------------------------------------------


def test_a_balanced_journal_is_accepted() -> None:
    tb = _tb()
    assert sum(p.debit_amount for p in tb.postings) == 1000
    assert sum(p.credit_amount for p in tb.postings) == 1000

    schedule = CutoverScheduleInput(
        description="Depreciation 07/2026",
        effective_date=date(2026, 7, 31),
        postings=_postings(),
    )
    assert len(schedule.postings) == 2


def test_an_unbalanced_journal_is_refused() -> None:
    with pytest.raises(ValidationError):
        OpeningTBInput(
            description="MIG-TB-001",
            effective_date=T0,
            postings=[
                CutoverPostingInput(account_code="1200", debit_amount=1000),
                CutoverPostingInput(account_code="3000", credit_amount=999),
            ],
        )


def test_a_journal_needs_at_least_two_postings() -> None:
    with pytest.raises(ValidationError):
        OpeningTBInput(
            description="MIG-TB-001",
            effective_date=T0,
            postings=[
                CutoverPostingInput(account_code="1200", debit_amount=1000)
            ],
        )


def test_a_posting_cannot_be_positive_on_both_sides_or_neither() -> None:
    with pytest.raises(ValidationError):
        CutoverPostingInput(
            account_code="1200", debit_amount=10, credit_amount=10
        )
    with pytest.raises(ValidationError):
        CutoverPostingInput(account_code="1200")


# ---------------------------------------------------------------------------
# Approval and hash rules
# ---------------------------------------------------------------------------


def test_approval_trims_text_and_defaults_a_naive_time_to_utc() -> None:
    approval = ApprovalInput(
        name="  A. Accountant  ",
        at=datetime(2026, 6, 30, 17, 0),
        scope="  entity + batch hash  ",
        hash=HASH_A,
    )
    assert approval.name == "A. Accountant"
    assert approval.scope == "entity + batch hash"
    assert approval.at == datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc)


def test_a_blank_approval_or_bad_hash_is_refused() -> None:
    with pytest.raises(ValidationError):
        ApprovalInput(name="   ", scope="entity", hash=HASH_A)
    with pytest.raises(ValidationError):
        ApprovalInput(name="A", scope="   ", hash=HASH_A)
    for bad in ("a" * 63, "a" * 65, "A" * 64, "g" * 64, "not-a-hash"):
        with pytest.raises(ValidationError):
            ApprovalInput(name="A", scope="entity", hash=bad)


def test_freeze_proof_hash_must_be_64_lowercase_hex() -> None:
    for bad in ("a" * 63, "A" * 64, "z" * 64, "x"):
        with pytest.raises(ValidationError):
            _request(freeze_proof_hash=bad)

    request = _request(freeze_proof_hash="  " + HASH_B + "  ")
    assert request.freeze_proof_hash == HASH_B


def test_statement_balance_codes_are_stripped() -> None:
    request = _request(statement_balances={" 1200 ": 1_000})
    assert request.statement_balances == {"1200": 1_000}

    with pytest.raises(ValidationError):
        _request(statement_balances={"  ": 1_000})


def test_rollback_reason_must_not_be_blank() -> None:
    assert MigrationRollbackRequest(reason="  mismatch ").reason == "mismatch"
    with pytest.raises(ValidationError):
        MigrationRollbackRequest(reason="   ")


# ---------------------------------------------------------------------------
# Retry safety and the recorded shape
# ---------------------------------------------------------------------------


def test_transaction_keys_are_deterministic_per_batch_and_part() -> None:
    batch_id = uuid.uuid4()
    other_batch = uuid.uuid4()

    assert _transaction_key(batch_id, "opening_tb") == _transaction_key(
        batch_id, "opening_tb"
    )
    assert _transaction_key(batch_id, "opening_tb") != _transaction_key(
        batch_id, "schedule:0"
    )
    assert _transaction_key(batch_id, "schedule:0") != _transaction_key(
        other_batch, "schedule:0"
    )


def test_counts_record_the_batch_shape() -> None:
    ar = _item().model_copy(
        update={
            "kind": "ar_invoice",
            "contact_id": uuid.uuid4(),
            "document_reference": "INV-1",
            "due_date": T0,
            "tax_code": "20%",
            "tax_amount_minor": 0,
        }
    )
    ap = ar.model_copy(update={"kind": "ap_bill", "external_id": "AP-1"})
    bank = _item()

    request = _request(
        opening_items=[ar, ap, bank],
        schedules=[
            CutoverScheduleInput(
                description="Depreciation 07/2026",
                effective_date=date(2026, 7, 31),
                postings=_postings(),
            )
        ],
    )

    assert MigrationBatchService._counts(request) == {
        "tb_lines": 2,
        "ar_items": 1,
        "ap_items": 1,
        "bank_items": 1,
        "schedules": 1,
    }
