"""Unit tests for FiscalYearService — periods, filing regimes, retained earnings."""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.account import Account
from src.models.year_end import FiscalYearClose
from src.services.fiscal_year_service import (
    AmbiguousRetainedEarningsAccountError,
    FilingPeriodSpec,
    FilingPeriodValidationError,
    FiscalYearLockedError,
    FiscalYearService,
    FiscalYearValidationError,
    RetainedEarningsAccountMissingError,
)


# ---------------------------------------------------------------------------
# parse_mm_dd / _date_with_mm_dd
# ---------------------------------------------------------------------------

def test_parse_mm_dd_valid() -> None:
    assert FiscalYearService.parse_mm_dd("04-06") == (4, 6)
    assert FiscalYearService.parse_mm_dd(" 12-31 ") == (12, 31)


@pytest.mark.parametrize("bad", ["", "4-6", "13-01", "00-10", "01-32", "01-00", "abcd", None])
def test_parse_mm_dd_invalid_raises(bad) -> None:
    with pytest.raises(FiscalYearValidationError) as excinfo:
        FiscalYearService.parse_mm_dd(bad)
    assert excinfo.value.status_code == 422
    assert excinfo.value.error_type == "fiscal_year_invalid"


def test_date_with_mm_dd_clamps_leap_day() -> None:
    assert FiscalYearService._date_with_mm_dd(2026, 2, 29) == date(2026, 2, 28)
    assert FiscalYearService._date_with_mm_dd(2028, 2, 29) == date(2028, 2, 29)


# ---------------------------------------------------------------------------
# derive_accounting_period / current_accounting_period
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("fy_start", "year_ending", "expected"),
    [
        ("04-06", date(2027, 4, 5), (date(2026, 4, 6), date(2027, 4, 5))),
        ("04-06", date(2026, 4, 5), (date(2025, 4, 6), date(2026, 4, 5))),
        ("01-01", date(2026, 12, 31), (date(2026, 1, 1), date(2026, 12, 31))),
        ("02-29", date(2028, 2, 28), (date(2027, 2, 28), date(2028, 2, 28))),
    ],
)
def test_derive_accounting_period(fy_start, year_ending, expected) -> None:
    assert FiscalYearService.derive_accounting_period(fy_start, year_ending) == expected


def test_derive_accounting_period_refuses_misaligned_yearend() -> None:
    with pytest.raises(FiscalYearValidationError) as excinfo:
        FiscalYearService.derive_accounting_period("04-06", date(2027, 4, 4))
    assert "not aligned" in excinfo.value.message


@pytest.mark.parametrize(
    ("fy_start", "as_of", "expected"),
    [
        ("04-06", date(2026, 12, 17), (date(2026, 4, 6), date(2027, 4, 5))),
        ("04-06", date(2026, 4, 5), (date(2025, 4, 6), date(2026, 4, 5))),
        ("04-06", date(2026, 4, 6), (date(2026, 4, 6), date(2027, 4, 5))),
        ("01-01", date(2026, 6, 15), (date(2026, 1, 1), date(2026, 12, 31))),
        ("02-29", date(2026, 2, 27), (date(2025, 2, 28), date(2026, 2, 27))),
        ("02-29", date(2026, 2, 28), (date(2026, 2, 28), date(2027, 2, 27))),
    ],
)
def test_current_accounting_period(fy_start, as_of, expected) -> None:
    assert FiscalYearService.current_accounting_period(fy_start, as_of) == expected


# ---------------------------------------------------------------------------
# ARD derivation and legal-type-aware defaults
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("ard", "expected"),
    [
        (date(2026, 3, 31), "04-01"),
        (date(2026, 6, 30), "07-01"),
        (date(2026, 12, 31), "01-01"),
        (date(2028, 2, 29), "03-01"),
    ],
)
def test_fiscal_year_start_for_ard(ard, expected) -> None:
    assert FiscalYearService.fiscal_year_start_for_ard(ard) == expected


@pytest.mark.parametrize(
    ("jurisdiction", "legal_type", "ard", "expected"),
    [
        ("GB", "sole_trader", None, "04-06"),
        ("GB", "partnership", None, "04-06"),
        ("GB", "limited_company", None, "04-01"),
        ("GB", "limited_company", date(2026, 6, 30), "07-01"),
        ("GB", "limited_company", date(2026, 12, 31), "01-01"),
        ("GB", "micro_entity", None, "04-06"),
        ("GB", "property_landlord", None, "04-06"),
        ("US", "llc", None, "01-01"),
        ("DE", "eu_limited", None, "01-01"),
    ],
)
def test_default_accounting_year_start(jurisdiction, legal_type, ard, expected) -> None:
    assert (
        FiscalYearService.default_accounting_year_start(jurisdiction, legal_type, ard)
        == expected
    )


# ---------------------------------------------------------------------------
# default_filing_period
# ---------------------------------------------------------------------------

def test_default_filing_period_uk_sole_trader_tax_year() -> None:
    spec = FiscalYearService.default_filing_period(
        "GB", "sole_trader", as_of=date(2026, 12, 17)
    )
    assert spec == FilingPeriodSpec(
        regime="uk_income_tax",
        start_date=date(2026, 4, 6),
        end_date=date(2027, 4, 5),
        label="Tax year 2026/27 (2026-04-06 to 2027-04-05)",
    )
    assert isinstance(spec, FilingPeriodSpec)


def test_default_filing_period_uk_partnership_before_6_april() -> None:
    spec = FiscalYearService.default_filing_period(
        "GB", "partnership", as_of=date(2026, 4, 5)
    )
    assert (spec.regime, spec.start_date, spec.end_date) == (
        "uk_income_tax",
        date(2025, 4, 6),
        date(2026, 4, 5),
    )
    assert spec.label == "Tax year 2025/26 (2025-04-06 to 2026-04-05)"


def test_default_filing_period_ltd_default_ard() -> None:
    spec = FiscalYearService.default_filing_period(
        "GB", "limited_company", as_of=date(2026, 12, 17)
    )
    assert (spec.regime, spec.start_date, spec.end_date) == (
        "uk_ct",
        date(2026, 4, 1),
        date(2027, 3, 31),
    )
    assert spec.label == "CT accounting period 2026-04-01 to 2027-03-31"


def test_default_filing_period_ltd_ard_derived() -> None:
    spec = FiscalYearService.default_filing_period(
        "GB",
        "limited_company",
        date(2026, 6, 30),
        as_of=date(2026, 12, 17),
    )
    assert (spec.regime, spec.start_date, spec.end_date) == (
        "uk_ct",
        date(2026, 7, 1),
        date(2027, 6, 30),
    )


@pytest.mark.parametrize(
    ("jurisdiction", "legal_type"),
    [
        ("GB", "property_landlord"),
        ("GB", "micro_entity"),
        ("GB", "other"),
        ("US", "llc"),
        ("DE", "eu_limited"),
    ],
)
def test_default_filing_period_requires_explicit_for_other_types(
    jurisdiction, legal_type
) -> None:
    with pytest.raises(FilingPeriodValidationError) as excinfo:
        FiscalYearService.default_filing_period(
            jurisdiction, legal_type, as_of=date(2026, 12, 17)
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.error_type == "filing_period_invalid"


# ---------------------------------------------------------------------------
# validate_filing_period
# ---------------------------------------------------------------------------

def test_validate_filing_period_income_tax_exact() -> None:
    FiscalYearService.validate_filing_period(
        "uk_income_tax", date(2026, 4, 6), date(2027, 4, 5)
    )


def test_validate_filing_period_income_tax_wrong_dates_refused() -> None:
    with pytest.raises(FilingPeriodValidationError):
        FiscalYearService.validate_filing_period(
            "uk_income_tax", date(2026, 4, 1), date(2027, 3, 31)
        )
    with pytest.raises(FilingPeriodValidationError):
        FiscalYearService.validate_filing_period(
            "uk_income_tax", date(2026, 4, 6), date(2027, 4, 6)
        )


def test_validate_filing_period_ct_twelve_months_and_shorter_allowed() -> None:
    FiscalYearService.validate_filing_period(
        "uk_ct", date(2025, 4, 1), date(2026, 3, 31)
    )
    FiscalYearService.validate_filing_period(
        "uk_ct", date(2025, 4, 1), date(2025, 12, 31)
    )


def test_validate_filing_period_ct_over_twelve_months_refused() -> None:
    with pytest.raises(FilingPeriodValidationError) as excinfo:
        FiscalYearService.validate_filing_period(
            "uk_ct", date(2025, 4, 1), date(2026, 4, 1)
        )
    assert "12 months" in excinfo.value.message


def test_validate_filing_period_custom_accepted() -> None:
    FiscalYearService.validate_filing_period(
        "custom_regime", date(2025, 2, 1), date(2026, 1, 31)
    )
    FiscalYearService.validate_filing_period(
        "some-other", date(2025, 1, 1), date(2025, 12, 31)
    )


def test_validate_filing_period_inverted_and_blank_refused() -> None:
    with pytest.raises(FilingPeriodValidationError):
        FiscalYearService.validate_filing_period(
            "custom", date(2026, 1, 1), date(2025, 12, 31)
        )
    with pytest.raises(FilingPeriodValidationError):
        FiscalYearService.validate_filing_period(
            "   ", date(2026, 1, 1), date(2026, 12, 31)
        )


# ---------------------------------------------------------------------------
# crosses_31_march / ct_apportionment_splits
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("start", "end", "expected"),
    [
        (date(2025, 1, 1), date(2025, 12, 31), True),
        (date(2025, 4, 1), date(2026, 3, 31), False),
        (date(2025, 3, 31), date(2026, 3, 31), True),
        (date(2025, 4, 1), date(2025, 12, 31), False),
        (date(2025, 1, 1), date(2025, 3, 31), False),
    ],
)
def test_crosses_31_march(start, end, expected) -> None:
    assert FiscalYearService.crosses_31_march(start, end) is expected


def test_ct_apportionment_splits_crossing_period() -> None:
    assert FiscalYearService.ct_apportionment_splits(
        date(2025, 1, 1), date(2025, 12, 31)
    ) == [
        (date(2025, 1, 1), date(2025, 3, 31)),
        (date(2025, 4, 1), date(2025, 12, 31)),
    ]


def test_ct_apportionment_splits_single_ct_year() -> None:
    assert FiscalYearService.ct_apportionment_splits(
        date(2025, 4, 1), date(2026, 3, 31)
    ) == [(date(2025, 4, 1), date(2026, 3, 31))]


# ---------------------------------------------------------------------------
# resolve_retained_earnings_account
# ---------------------------------------------------------------------------

def _account(**overrides) -> Account:
    defaults = {
        "id": uuid.uuid4(),
        "entity_id": uuid.uuid4(),
        "code": "3200",
        "name": "Retained Earnings",
        "category": "Equity",
        "type": "Equity",
        "is_active": True,
    }
    defaults.update(overrides)
    return Account(**defaults)


def _scalars_result(accounts: list[Account]) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = accounts
    return result


@pytest.mark.asyncio
async def test_resolve_retained_earnings_explicit_valid() -> None:
    entity_id = uuid.uuid4()
    account = _account(entity_id=entity_id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=account)

    resolved = await FiscalYearService.resolve_retained_earnings_account(
        db, entity_id, explicit_account_id=account.id
    )
    assert resolved is account
    db.get.assert_awaited_once_with(Account, account.id)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_retained_earnings_explicit_missing_or_wrong_entity() -> None:
    entity_id = uuid.uuid4()
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    with pytest.raises(RetainedEarningsAccountMissingError) as excinfo:
        await FiscalYearService.resolve_retained_earnings_account(
            db, entity_id, explicit_account_id=uuid.uuid4()
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "retained_earnings_missing"

    other = _account(entity_id=uuid.uuid4())
    db.get = AsyncMock(return_value=other)
    with pytest.raises(RetainedEarningsAccountMissingError):
        await FiscalYearService.resolve_retained_earnings_account(
            db, entity_id, explicit_account_id=other.id
        )


@pytest.mark.asyncio
async def test_resolve_retained_earnings_explicit_wrong_category() -> None:
    entity_id = uuid.uuid4()
    account = _account(entity_id=entity_id, category="Revenue", type="Revenue")
    db = AsyncMock()
    db.get = AsyncMock(return_value=account)
    with pytest.raises(FiscalYearValidationError) as excinfo:
        await FiscalYearService.resolve_retained_earnings_account(
            db, entity_id, explicit_account_id=account.id
        )
    assert excinfo.value.status_code == 422
    assert excinfo.value.error_type == "fiscal_year_invalid"


@pytest.mark.asyncio
async def test_resolve_retained_earnings_auto_unique() -> None:
    entity_id = uuid.uuid4()
    account = _account(entity_id=entity_id)
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_result([account]))

    resolved = await FiscalYearService.resolve_retained_earnings_account(db, entity_id)
    assert resolved is account


@pytest.mark.asyncio
async def test_resolve_retained_earnings_auto_missing() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_result([]))
    with pytest.raises(RetainedEarningsAccountMissingError):
        await FiscalYearService.resolve_retained_earnings_account(db, uuid.uuid4())


@pytest.mark.asyncio
async def test_resolve_retained_earnings_auto_ambiguous() -> None:
    entity_id = uuid.uuid4()
    db = AsyncMock()
    db.execute = AsyncMock(
        return_value=_scalars_result(
            [
                _account(entity_id=entity_id, name="Retained Earnings"),
                _account(entity_id=entity_id, name="Retained earnings b/f"),
            ]
        )
    )
    with pytest.raises(AmbiguousRetainedEarningsAccountError) as excinfo:
        await FiscalYearService.resolve_retained_earnings_account(db, entity_id)
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "retained_earnings_ambiguous"


@pytest.mark.asyncio
async def test_resolve_retained_earnings_query_filters_active_equity_retained() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_result([]))
    with pytest.raises(RetainedEarningsAccountMissingError):
        await FiscalYearService.resolve_retained_earnings_account(db, uuid.uuid4())

    stmt = db.execute.await_args.args[0]
    sql = str(stmt.compile(compile_kwargs={"literal_binds": True})).lower()
    assert "is_active is true" in sql
    assert "category = 'equity'" in sql
    assert "retained" in sql
    assert "entity_id" in sql


# ---------------------------------------------------------------------------
# assert_fiscal_year_mutable
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_assert_fiscal_year_mutable_unchanged_never_queries() -> None:
    db = AsyncMock()
    await FiscalYearService.assert_fiscal_year_mutable(
        db, uuid.uuid4(), "04-06", "04-06"
    )
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_assert_fiscal_year_mutable_no_closes_allowed() -> None:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)

    await FiscalYearService.assert_fiscal_year_mutable(
        db, uuid.uuid4(), "04-06", "01-01"
    )
    stmt = db.execute.await_args.args[0]
    sql = str(stmt).lower()
    assert "fiscal_year_closes" in sql
    assert "entity_id" in sql


@pytest.mark.asyncio
async def test_assert_fiscal_year_mutable_close_exists_blocked() -> None:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = uuid.uuid4()
    db.execute = AsyncMock(return_value=result)

    with pytest.raises(FiscalYearLockedError) as excinfo:
        await FiscalYearService.assert_fiscal_year_mutable(
            db, uuid.uuid4(), "04-06", "01-01"
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "fiscal_year_locked"
    # Sanity: the model referenced is the slice-1 close table.
    assert FiscalYearClose.__tablename__ == "fiscal_year_closes"
