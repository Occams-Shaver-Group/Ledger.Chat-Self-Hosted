"""Unit tests for YearEndCloseService pure helpers and state refusals."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from src.models.entity import Entity
from src.models.year_end import FiscalYearClose
from src.services.year_end_close_service import (
    CLOSE_APPROVER_ROLES,
    CLOSE_IDEMPOTENCY_NAMESPACE,
    YEAR_END_LOCK_KEY_BASE,
    ClosingJournalLines,
    ClosingPosting,
    ReviewCheck,
    ReviewResult,
    YearEndApprovalRequiredError,
    YearEndAuthorizationError,
    YearEndBlockedError,
    YearEndCloseService,
    YearEndError,
    YearEndNotFoundError,
    YearEndStateError,
    YearEndValidationError,
    build_closing_journal_lines,
    close_idempotency_key,
    needs_second_approval,
    year_end_lock_key,
)

RET = uuid.UUID("11111111-1111-1111-1111-111111111111")
REV_A = uuid.UUID("22222222-2222-2222-2222-222222222222")
REV_B = uuid.UUID("33333333-3333-3333-3333-333333333333")
EXP_A = uuid.UUID("44444444-4444-4444-4444-444444444444")
EXP_B = uuid.UUID("55555555-5555-5555-5555-555555555555")
CONTRA_REV = uuid.UUID("66666666-6666-6666-6666-666666666666")
CONTRA_EXP = uuid.UUID("77777777-7777-7777-7777-777777777777")
DIRECT_COST = uuid.UUID("88888888-8888-8888-8888-888888888888")


def _by_account(postings: list[ClosingPosting]) -> dict[uuid.UUID, ClosingPosting]:
    return {p.account_id: p for p in postings}


def _assert_balanced_and_clean(postings: list[ClosingPosting]) -> None:
    assert sum(p.debit_amount for p in postings) == sum(
        p.credit_amount for p in postings
    )
    for posting in postings:
        assert (posting.debit_amount > 0) != (posting.credit_amount > 0)


# ---------------------------------------------------------------------------
# build_closing_journal_lines
# ---------------------------------------------------------------------------


def test_revenue_only_profit() -> None:
    lines = build_closing_journal_lines({REV_A: -100_000}, RET)
    assert lines.net_profit_minor == 100_000
    assert not lines.is_zero
    by_acct = _by_account(lines.postings)
    assert len(lines.postings) == 2
    assert by_acct[REV_A] == ClosingPosting(REV_A, 100_000, 0)
    assert by_acct[RET] == ClosingPosting(RET, 0, 100_000)
    _assert_balanced_and_clean(lines.postings)


def test_expense_only_loss() -> None:
    lines = build_closing_journal_lines({EXP_A: 40_000}, RET)
    assert lines.net_profit_minor == -40_000
    by_acct = _by_account(lines.postings)
    assert by_acct[EXP_A] == ClosingPosting(EXP_A, 0, 40_000)
    assert by_acct[RET] == ClosingPosting(RET, 40_000, 0)
    _assert_balanced_and_clean(lines.postings)


def test_mixed_profit_credit_direction() -> None:
    lines = build_closing_journal_lines({REV_A: -100_000, EXP_A: 30_000}, RET)
    assert lines.net_profit_minor == 70_000
    by_acct = _by_account(lines.postings)
    assert by_acct[REV_A] == ClosingPosting(REV_A, 100_000, 0)
    assert by_acct[EXP_A] == ClosingPosting(EXP_A, 0, 30_000)
    assert by_acct[RET] == ClosingPosting(RET, 0, 70_000)
    _assert_balanced_and_clean(lines.postings)


def test_mixed_loss_debit_direction() -> None:
    lines = build_closing_journal_lines({REV_A: -50_000, EXP_A: 80_000}, RET)
    assert lines.net_profit_minor == -30_000
    by_acct = _by_account(lines.postings)
    assert by_acct[REV_A] == ClosingPosting(REV_A, 50_000, 0)
    assert by_acct[EXP_A] == ClosingPosting(EXP_A, 0, 80_000)
    assert by_acct[RET] == ClosingPosting(RET, 30_000, 0)
    _assert_balanced_and_clean(lines.postings)


def test_zero_activity_returns_empty() -> None:
    empty = build_closing_journal_lines({}, RET)
    assert empty.net_profit_minor == 0
    assert empty.postings == []
    assert empty.is_zero

    only_zero = build_closing_journal_lines({REV_A: 0, EXP_A: 0}, RET)
    assert only_zero.net_profit_minor == 0
    assert only_zero.postings == []
    assert only_zero.is_zero


def test_multi_account_and_zeros_skipped() -> None:
    lines = build_closing_journal_lines(
        {
            REV_A: -120_000,
            REV_B: -30_000,
            EXP_A: 45_000,
            EXP_B: 5_000,
            CONTRA_REV: 0,
        },
        RET,
    )
    assert lines.net_profit_minor == 100_000
    by_acct = _by_account(lines.postings)
    assert set(by_acct) == {REV_A, REV_B, EXP_A, EXP_B, RET}
    assert by_acct[REV_A] == ClosingPosting(REV_A, 120_000, 0)
    assert by_acct[REV_B] == ClosingPosting(REV_B, 30_000, 0)
    assert by_acct[EXP_A] == ClosingPosting(EXP_A, 0, 45_000)
    assert by_acct[EXP_B] == ClosingPosting(EXP_B, 0, 5_000)
    assert by_acct[RET] == ClosingPosting(RET, 0, 100_000)
    _assert_balanced_and_clean(lines.postings)


def test_contra_revenue_debit_balance_is_credited() -> None:
    # Normal revenue is credit (-1000); contra revenue carries a debit (+50).
    lines = build_closing_journal_lines(
        {REV_A: -100_000, CONTRA_REV: 5_000}, RET
    )
    assert lines.net_profit_minor == 95_000
    by_acct = _by_account(lines.postings)
    assert by_acct[CONTRA_REV] == ClosingPosting(CONTRA_REV, 0, 5_000)
    assert by_acct[REV_A] == ClosingPosting(REV_A, 100_000, 0)
    assert by_acct[RET] == ClosingPosting(RET, 0, 95_000)
    _assert_balanced_and_clean(lines.postings)


def test_contra_expense_credit_balance_is_debited() -> None:
    # Expense debit (+300); contra expense credit (-20) reduces the expense.
    lines = build_closing_journal_lines(
        {EXP_A: 30_000, CONTRA_EXP: -2_000}, RET
    )
    assert lines.net_profit_minor == -28_000
    by_acct = _by_account(lines.postings)
    assert by_acct[CONTRA_EXP] == ClosingPosting(CONTRA_EXP, 2_000, 0)
    assert by_acct[EXP_A] == ClosingPosting(EXP_A, 0, 30_000)
    assert by_acct[RET] == ClosingPosting(RET, 28_000, 0)
    _assert_balanced_and_clean(lines.postings)


def test_direct_cost_included_as_provided() -> None:
    lines = build_closing_journal_lines(
        {REV_A: -80_000, DIRECT_COST: 10_000}, RET
    )
    assert lines.net_profit_minor == 70_000
    by_acct = _by_account(lines.postings)
    assert by_acct[DIRECT_COST] == ClosingPosting(DIRECT_COST, 0, 10_000)
    assert by_acct[REV_A] == ClosingPosting(REV_A, 80_000, 0)
    assert by_acct[RET] == ClosingPosting(RET, 0, 70_000)
    _assert_balanced_and_clean(lines.postings)


@pytest.mark.parametrize(
    "balances",
    [
        {REV_A: -100_000},
        {EXP_A: 40_000},
        {REV_A: -100_000, EXP_A: 30_000},
        {REV_A: -50_000, EXP_A: 80_000},
        {REV_A: -120_000, REV_B: -30_000, EXP_A: 45_000, EXP_B: 5_000},
        {REV_A: -100_000, CONTRA_REV: 5_000, CONTRA_EXP: -2_000},
    ],
)
def test_journal_is_balanced_and_has_no_zero_lines(balances) -> None:
    lines = build_closing_journal_lines(balances, RET)
    _assert_balanced_and_clean(lines.postings)
    assert all(
        p.debit_amount > 0 or p.credit_amount > 0 for p in lines.postings
    )
    assert lines.net_profit_minor == -sum(balances.values())


# ---------------------------------------------------------------------------
# close_idempotency_key
# ---------------------------------------------------------------------------


def test_close_idempotency_key_deterministic() -> None:
    close_id = uuid.uuid4()
    first = close_idempotency_key(close_id)
    second = close_idempotency_key(close_id)
    assert first == second
    assert isinstance(first, uuid.UUID)
    assert first == uuid.uuid5(CLOSE_IDEMPOTENCY_NAMESPACE, str(close_id))


def test_close_idempotency_key_differs_per_close() -> None:
    assert close_idempotency_key(uuid.uuid4()) != close_idempotency_key(
        uuid.uuid4()
    )


# ---------------------------------------------------------------------------
# year_end_lock_key
# ---------------------------------------------------------------------------


def test_year_end_lock_key_deterministic_and_in_range() -> None:
    entity_id = uuid.uuid4()
    day = date(2026, 3, 31)
    key = year_end_lock_key(entity_id, day)
    assert key == year_end_lock_key(entity_id, day)
    assert YEAR_END_LOCK_KEY_BASE <= key <= 8_431_199_999
    assert key != 7_431_000_002
    assert key != 7_431_100_000


def test_year_end_lock_key_varies_by_entity_and_date() -> None:
    entity_a = uuid.uuid4()
    entity_b = uuid.uuid4()
    day_a = date(2026, 3, 31)
    day_b = date(2027, 3, 31)
    keys = {
        year_end_lock_key(entity_a, day_a),
        year_end_lock_key(entity_a, day_b),
        year_end_lock_key(entity_b, day_a),
    }
    assert len(keys) == 3
    assert all(not (7_431_000_002 <= k <= 7_431_100_000) for k in keys)


# ---------------------------------------------------------------------------
# needs_second_approval
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("dual", "count", "expected"),
    [
        (False, 0, False),
        (False, 1, False),
        (False, 5, False),
        (True, 0, False),
        (True, 1, True),
        (True, 3, True),
    ],
)
def test_needs_second_approval_truth_table(dual, count, expected) -> None:
    assert needs_second_approval(dual, count) is expected


# ---------------------------------------------------------------------------
# ReviewResult / ReviewCheck / exceptions
# ---------------------------------------------------------------------------


def test_review_result_blocking_warnings_ok() -> None:
    close_id = uuid.uuid4()
    checks = [
        ReviewCheck("a", "blocking", True, "ok"),
        ReviewCheck("b", "blocking", False, "blocked"),
        ReviewCheck("c", "warning", True, "ok"),
        ReviewCheck("d", "warning", False, "warn"),
    ]
    result = ReviewResult(close_id=close_id, checks=checks)
    assert [c.key for c in result.blocking] == ["b"]
    assert [c.key for c in result.warnings] == ["d"]
    assert result.ok is False

    clean = ReviewResult(close_id=close_id, checks=[checks[0], checks[2]])
    assert clean.ok is True
    assert clean.blocking == []
    assert clean.warnings == []


def test_review_check_rejects_unknown_severity() -> None:
    with pytest.raises(ValueError):
        ReviewCheck("x", "fatal", False, "nope")


def test_exception_attributes() -> None:
    not_found = YearEndNotFoundError("missing")
    assert isinstance(not_found, YearEndError)
    assert (not_found.status_code, not_found.error_type) == (
        404,
        "year_end_not_found",
    )

    invalid = YearEndValidationError("bad")
    assert (invalid.status_code, invalid.error_type) == (
        422,
        "year_end_invalid",
    )

    state = YearEndStateError("bad state")
    assert (state.status_code, state.error_type) == (
        409,
        "invalid_close_state",
    )

    blocked = YearEndBlockedError(blockers=["x", "y"])
    assert (blocked.status_code, blocked.error_type) == (
        409,
        "close_blocked",
    )
    assert blocked.blockers == ["x", "y"]

    req_id = uuid.uuid4()
    approval = YearEndApprovalRequiredError(approval_request_id=req_id)
    assert (approval.status_code, approval.error_type) == (
        409,
        "approval_required",
    )
    assert approval.approval_request_id == req_id

    forbidden = YearEndAuthorizationError("no")
    assert (forbidden.status_code, forbidden.error_type) == (
        403,
        "forbidden",
    )
    second = YearEndAuthorizationError(
        "no", error_type="second_approver_required"
    )
    assert second.error_type == "second_approver_required"
    assert CLOSE_APPROVER_ROLES == ("owner", "admin")


# ---------------------------------------------------------------------------
# Service-level state refusals (fake session, no DB)
# ---------------------------------------------------------------------------


class _FakeDb:
    """Minimal AsyncSession double for pre-query refusals."""

    def __init__(self, objects=()) -> None:
        self._objects = {(type(obj), obj.id): obj for obj in objects}
        self.bind = None
        self.get_calls = 0

    async def get(self, model, ident, **kwargs):
        self.get_calls += 1
        return self._objects.get((model, ident))


def _close(status: str = "open") -> FiscalYearClose:
    return FiscalYearClose(
        id=uuid.uuid4(),
        entity_id=uuid.uuid4(),
        fiscal_year_start=date(2025, 4, 1),
        fiscal_year_end=date(2026, 3, 31),
        status=status,
    )


def _entity(entity_id: uuid.UUID) -> Entity:
    return Entity(
        id=entity_id,
        name="Test Ltd",
        legal_type="limited_company",
        jurisdiction="GB",
        currency="GBP",
        fiscal_year_start="04-01",
        ledger_name=f"entity-{entity_id.hex[:8]}",
        created_by=uuid.uuid4(),
    )


@pytest.mark.asyncio
async def test_close_period_refuses_closed_close() -> None:
    close = _close("closed")
    entity = _entity(close.entity_id)
    db = _FakeDb([close, entity])
    actor = SimpleNamespace(id=uuid.uuid4(), role="owner")
    with pytest.raises(YearEndStateError) as excinfo:
        await YearEndCloseService.close_period(db, close.id, actor)
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "invalid_close_state"


@pytest.mark.asyncio
async def test_close_period_refuses_non_owner_admin() -> None:
    close = _close("open")
    entity = _entity(close.entity_id)
    db = _FakeDb([close, entity])
    actor = SimpleNamespace(id=uuid.uuid4(), role="bookkeeper")
    with pytest.raises(YearEndAuthorizationError) as excinfo:
        await YearEndCloseService.close_period(db, close.id, actor)
    assert excinfo.value.status_code == 403
    assert excinfo.value.error_type == "forbidden"


@pytest.mark.asyncio
async def test_review_period_refuses_closed_close() -> None:
    close = _close("closed")
    db = _FakeDb([close])
    with pytest.raises(YearEndStateError) as excinfo:
        await YearEndCloseService.review_period(db, close.id)
    assert excinfo.value.status_code == 409


@pytest.mark.asyncio
async def test_reopen_period_refuses_blank_reason() -> None:
    db = _FakeDb()
    actor = SimpleNamespace(id=uuid.uuid4(), role="owner")
    with pytest.raises(YearEndValidationError) as excinfo:
        await YearEndCloseService.reopen_period(
            db, uuid.uuid4(), actor, "   "
        )
    assert excinfo.value.status_code == 422
    assert db.get_calls == 0


@pytest.mark.asyncio
async def test_reopen_period_refuses_non_owner_admin() -> None:
    close = _close("closed")
    entity = _entity(close.entity_id)
    db = _FakeDb([close, entity])
    actor = SimpleNamespace(id=uuid.uuid4(), role="accountant")
    with pytest.raises(YearEndAuthorizationError) as excinfo:
        await YearEndCloseService.reopen_period(
            db, close.id, actor, "fix error"
        )
    assert excinfo.value.status_code == 403


@pytest.mark.asyncio
async def test_get_close_missing_raises_not_found() -> None:
    db = _FakeDb()
    with pytest.raises(YearEndNotFoundError) as excinfo:
        await YearEndCloseService.get_close(db, uuid.uuid4())
    assert excinfo.value.status_code == 404


@pytest.mark.asyncio
async def test_open_period_missing_entity_raises_validation() -> None:
    db = _FakeDb()
    with pytest.raises(YearEndValidationError) as excinfo:
        await YearEndCloseService.open_period(
            db, uuid.uuid4(), date(2026, 3, 31)
        )
    assert excinfo.value.status_code == 422


@pytest.mark.asyncio
async def test_acquire_year_end_lock_noop_on_non_postgres() -> None:
    db = _FakeDb()
    db.execute = None  # would fail if called
    await YearEndCloseService._acquire_year_end_lock(
        db, uuid.uuid4(), date(2026, 3, 31)
    )
