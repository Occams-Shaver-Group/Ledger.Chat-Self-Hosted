"""Fiscal-year, filing-period and retained-earnings rules — year-end close.

Pure date/period arithmetic plus two small database readers. No posting or
close lifecycle lives here (that is the close service); this module owns the
rules every other year-end service reads so the accounting period, filing
period and retained-earnings account are resolved in exactly one place.
"""

from __future__ import annotations

import calendar
import re
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.year_end import FiscalYearClose
from src.services.jurisdiction_profiles import profile_for

#: UK tax year start (6 April) — sole traders and partnerships.
UK_TAX_YEAR_START = "04-06"
#: Default UK corporation-tax accounting year start (1 April).
DEFAULT_CT_ACCOUNTING_YEAR_START = "04-01"
#: A UK CT accounting period may not exceed 12 months.
CT_MAX_PERIOD_MONTHS = 12
#: Regimes with statutory default rules. Any other non-empty regime is a
#: custom regime (date-order validation only).
VALID_FILING_REGIMES = ("uk_ct", "uk_income_tax")

_MM_DD_RE = re.compile(r"^(\d{2})-(\d{2})$")


class FiscalYearError(Exception):
    """Base exception for fiscal-year errors (mirrors EntityServiceError)."""

    def __init__(
        self,
        message: str,
        status_code: int = 422,
        error_type: Optional[str] = None,
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


class FiscalYearValidationError(FiscalYearError):
    """Invalid fiscal-year start, year ending or retained-earnings choice."""

    def __init__(
        self,
        message: str,
        status_code: int = 422,
        error_type: str = "fiscal_year_invalid",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class FilingPeriodValidationError(FiscalYearError):
    """Invalid filing period, or no default period for this entity type."""

    def __init__(
        self,
        message: str,
        status_code: int = 422,
        error_type: str = "filing_period_invalid",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class RetainedEarningsAccountMissingError(FiscalYearError):
    """No retained-earnings equity account could be found for the entity."""

    def __init__(
        self,
        message: str,
        status_code: int = 409,
        error_type: str = "retained_earnings_missing",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class AmbiguousRetainedEarningsAccountError(FiscalYearError):
    """More than one retained-earnings equity account exists — never guess."""

    def __init__(
        self,
        message: str,
        status_code: int = 409,
        error_type: str = "retained_earnings_ambiguous",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class FiscalYearLockedError(FiscalYearError):
    """fiscal_year_start cannot change once a fiscal-year close exists."""

    def __init__(
        self,
        message: str,
        status_code: int = 409,
        error_type: str = "fiscal_year_locked",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


@dataclass(frozen=True)
class FilingPeriodSpec:
    """A suggested/declared statutory filing period."""

    regime: str
    start_date: date
    end_date: date
    label: str


class FiscalYearService:
    """Stateless fiscal-year, filing-period and retained-earnings rules."""

    @staticmethod
    def parse_mm_dd(value: str) -> tuple[int, int]:
        """Parse and validate ``MM-DD`` (month 01-12, day 01-31)."""
        normalized = (value or "").strip()
        match = _MM_DD_RE.match(normalized)
        if match is None:
            raise FiscalYearValidationError(
                "fiscal_year_start must be MM-DD with month 01-12 and day 01-31"
            )
        month, day = int(match.group(1)), int(match.group(2))
        if not 1 <= month <= 12 or not 1 <= day <= 31:
            raise FiscalYearValidationError(
                "fiscal_year_start must be MM-DD with month 01-12 and day 01-31"
            )
        return month, day

    @staticmethod
    def _date_with_mm_dd(year: int, month: int, day: int) -> date:
        """Build a date, clamping to the month's last valid day.

        ``02-29`` in a non-leap year is 28 February; any other overflow day
        (e.g. ``04-31``) clamps to the month end as well.
        """
        last_day = calendar.monthrange(year, month)[1]
        return date(year, month, min(day, last_day))

    @staticmethod
    def derive_accounting_period(
        fiscal_year_start: str, year_ending: date
    ) -> tuple[date, date]:
        """Return the accounting period that ends on ``year_ending``.

        The period starts on the most recent occurrence of ``fiscal_year_start``
        on or before ``year_ending`` and ends the day before the next
        occurrence. Refuses a year ending that is not aligned.
        """
        month, day = FiscalYearService.parse_mm_dd(fiscal_year_start)
        candidate = FiscalYearService._date_with_mm_dd(
            year_ending.year, month, day
        )
        if candidate <= year_ending:
            start_year = year_ending.year
        else:
            start_year = year_ending.year - 1
        start = FiscalYearService._date_with_mm_dd(start_year, month, day)
        next_start = FiscalYearService._date_with_mm_dd(
            start.year + 1, month, day
        )
        end = next_start - timedelta(days=1)
        if end != year_ending:
            raise FiscalYearValidationError(
                f"year ending {year_ending.isoformat()} is not aligned to "
                f"fiscal_year_start {fiscal_year_start!r}"
            )
        return start, end

    @staticmethod
    def current_accounting_period(
        fiscal_year_start: str, as_of: date
    ) -> tuple[date, date]:
        """Return the accounting year containing ``as_of``."""
        month, day = FiscalYearService.parse_mm_dd(fiscal_year_start)
        candidate = FiscalYearService._date_with_mm_dd(as_of.year, month, day)
        if candidate <= as_of:
            start_year = as_of.year
        else:
            start_year = as_of.year - 1
        start = FiscalYearService._date_with_mm_dd(start_year, month, day)
        next_start = FiscalYearService._date_with_mm_dd(
            start.year + 1, month, day
        )
        end = next_start - timedelta(days=1)
        return start, end

    @staticmethod
    def fiscal_year_start_for_ard(ard: date) -> str:
        """Return the ``MM-DD`` of the day after the accounting reference date."""
        return (ard + timedelta(days=1)).strftime("%m-%d")

    @staticmethod
    def default_accounting_year_start(
        jurisdiction: str,
        legal_type: str,
        accounting_reference_date: Optional[date] = None,
    ) -> str:
        """Legal-type-aware default ``fiscal_year_start`` for a new entity."""
        profile = profile_for(jurisdiction)
        legal = (legal_type or "").strip().lower()
        if profile.code == "GB":
            if legal in ("sole_trader", "partnership"):
                return UK_TAX_YEAR_START
            if legal == "limited_company":
                if accounting_reference_date is not None:
                    return FiscalYearService.fiscal_year_start_for_ard(
                        accounting_reference_date
                    )
                return DEFAULT_CT_ACCOUNTING_YEAR_START
        return profile.fiscal_year_default

    @staticmethod
    def default_filing_period(
        jurisdiction: str,
        legal_type: str,
        accounting_reference_date: Optional[date] = None,
        *,
        as_of: date,
    ) -> FilingPeriodSpec:
        """Suggest the statutory filing period for a new entity.

        Only the legal types with a statutory default are answered; anything
        else demands an explicit period rather than guessing.
        """
        profile = profile_for(jurisdiction)
        legal = (legal_type or "").strip().lower()

        if profile.code == "GB" and legal in ("sole_trader", "partnership"):
            tax_year_start = date(as_of.year, 4, 6)
            if as_of < tax_year_start:
                tax_year_start = date(as_of.year - 1, 4, 6)
            tax_year_end = date(tax_year_start.year + 1, 4, 5)
            label = (
                f"Tax year {tax_year_start.year}/"
                f"{(tax_year_start.year + 1) % 100:02d} "
                f"({tax_year_start.isoformat()} to {tax_year_end.isoformat()})"
            )
            return FilingPeriodSpec(
                regime="uk_income_tax",
                start_date=tax_year_start,
                end_date=tax_year_end,
                label=label,
            )

        if profile.code == "GB" and legal == "limited_company":
            if accounting_reference_date is not None:
                ard_month = accounting_reference_date.month
                ard_day = accounting_reference_date.day
            else:
                ard_month, ard_day = 3, 31
            end = FiscalYearService._date_with_mm_dd(
                as_of.year, ard_month, ard_day
            )
            if end < as_of:
                end = FiscalYearService._date_with_mm_dd(
                    as_of.year + 1, ard_month, ard_day
                )
            previous_ard = FiscalYearService._date_with_mm_dd(
                end.year - 1, ard_month, ard_day
            )
            start = previous_ard + timedelta(days=1)
            return FilingPeriodSpec(
                regime="uk_ct",
                start_date=start,
                end_date=end,
                label=(
                    f"CT accounting period {start.isoformat()} to "
                    f"{end.isoformat()}"
                ),
            )

        raise FilingPeriodValidationError(
            "no default filing period exists for this jurisdiction/legal type; "
            "an explicit filing period is required"
        )

    @staticmethod
    def validate_filing_period(
        regime: str, start_date: date, end_date: date
    ) -> None:
        """Validate a filing period against its regime's statutory rules."""
        key = (regime or "").strip().lower()
        if not key:
            raise FilingPeriodValidationError("filing period regime is required")
        if end_date < start_date:
            raise FilingPeriodValidationError(
                "filing period end_date must be on or after start_date"
            )

        if key == "uk_income_tax":
            expected_end = FiscalYearService._date_with_mm_dd(
                start_date.year + 1, 4, 5
            )
            if (
                (start_date.month, start_date.day) != (4, 6)
                or end_date != expected_end
            ):
                raise FilingPeriodValidationError(
                    "uk_income_tax filing period must run from 6 April to "
                    "5 April of the following year"
                )
        elif key == "uk_ct":
            max_end = (
                FiscalYearService._date_with_mm_dd(
                    start_date.year + 1, start_date.month, start_date.day
                )
                - timedelta(days=1)
            )
            if end_date > max_end:
                raise FilingPeriodValidationError(
                    "uk_ct filing period cannot exceed 12 months"
                )

    @staticmethod
    def crosses_31_march(start_date: date, end_date: date) -> bool:
        """True when a 31 March boundary falls in ``[start_date, end_date)``."""
        if end_date <= start_date:
            return False
        boundary_year = (
            start_date.year
            if date(start_date.year, 3, 31) >= start_date
            else start_date.year + 1
        )
        boundary = date(boundary_year, 3, 31)
        return boundary < end_date

    @staticmethod
    def ct_apportionment_splits(
        start_date: date, end_date: date
    ) -> list[tuple[date, date]]:
        """Split an inclusive period at CT financial-year boundaries (1 Apr)."""
        if end_date < start_date:
            return []
        segments: list[tuple[date, date]] = []
        segment_start = start_date
        while segment_start <= end_date:
            if date(segment_start.year, 3, 31) >= segment_start:
                ct_year_end = date(segment_start.year, 3, 31)
            else:
                ct_year_end = date(segment_start.year + 1, 3, 31)
            segment_end = min(end_date, ct_year_end)
            segments.append((segment_start, segment_end))
            segment_start = segment_end + timedelta(days=1)
        return segments

    @staticmethod
    async def resolve_retained_earnings_account(
        db: AsyncSession,
        entity_id: uuid.UUID,
        explicit_account_id: Optional[uuid.UUID] = None,
    ) -> Account:
        """Resolve the equity account that receives the year's result.

        An explicit account must exist, belong to the entity and be Equity.
        Otherwise the unique active Equity account whose name contains
        "retained" is used; zero or several is an error — never a guess.
        """
        if explicit_account_id is not None:
            account = await db.get(Account, explicit_account_id)
            if account is None or account.entity_id != entity_id:
                raise RetainedEarningsAccountMissingError(
                    f"retained earnings account {explicit_account_id} was not "
                    f"found for entity {entity_id}"
                )
            if account.category != "Equity":
                raise FiscalYearValidationError(
                    f"account {explicit_account_id} is not an Equity account "
                    f"(category {account.category!r})"
                )
            return account

        stmt = select(Account).where(
            Account.entity_id == entity_id,
            Account.category == "Equity",
            Account.is_active.is_(True),
            Account.name.ilike("%retained%"),
        )
        result = await db.execute(stmt)
        accounts = list(result.scalars().all())
        if not accounts:
            raise RetainedEarningsAccountMissingError(
                f"no active retained-earnings equity account found for entity "
                f"{entity_id}"
            )
        if len(accounts) > 1:
            raise AmbiguousRetainedEarningsAccountError(
                f"multiple retained-earnings equity accounts found for entity "
                f"{entity_id}: {', '.join(str(a.id) for a in accounts)}"
            )
        return accounts[0]

    @staticmethod
    async def assert_fiscal_year_mutable(
        db: AsyncSession,
        entity_id: uuid.UUID,
        current_start: str,
        new_start: str,
    ) -> None:
        """Refuse a fiscal_year_start change once any close row exists."""
        if new_start == current_start:
            return
        stmt = (
            select(FiscalYearClose.id)
            .where(FiscalYearClose.entity_id == entity_id)
            .limit(1)
        )
        result = await db.execute(stmt)
        if result.scalar_one_or_none() is not None:
            raise FiscalYearLockedError(
                "fiscal_year_start cannot be changed because a fiscal year "
                "close already exists for this entity"
            )
