"""Year-end close / reopen service — close lifecycle and closing journals.

Opens, reviews, closes and reopens a fiscal year.  The accounting rules
(period arithmetic, filing-period validation, retained-earnings resolution)
live in :mod:`src.services.fiscal_year_service`; posting lives in
:mod:`src.services.transaction_service`; approval policy in
:mod:`src.services.approval_service`.  This module composes them:

* the closing journal zeroes every Revenue/Expense account (including
  contra balances) against the retained-earnings equity account;
* the close row's id is the deterministic idempotency key namespace for its
  closing journal, so a retried close can never post twice;
* a per-entity/per-year advisory lock serialises concurrent closes;
* reopening reverses the closing journal on the fiscal year end, restores
  the prior period lock and marks the pack superseded;
* close and reopen require owner/admin authority, with a second distinct
  owner/admin when dual approval is enabled and another exists.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Mapping, Optional

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.approval import ApprovalRequest, ApprovalStep
from src.models.bank_account import BankAccount
from src.models.entity import Entity
from src.models.invoice import Invoice
from src.models.migration import MigrationBatch
from src.models.reconciliation import ReconciliationSession
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.models.vat import VatPeriod
from src.models.year_end import (
    FilingPeriod,
    FiscalYearClose,
    PeriodLock,
    YearEndAuditEvent,
    YearEndPackFile,
)
from src.services.approval_service import ApprovalService
from src.services.fiscal_year_service import FiscalYearError, FiscalYearService
from src.services.transaction_service import TransactionService
from src.validators.transaction import PostingCreate, TransactionCreate

#: Fixed UUID namespace for year-end closing-journal idempotency keys.
#: NEVER change this literal: existing close journals are addressed by
#: ``uuid5(CLOSE_IDEMPOTENCY_NAMESPACE, str(close.id))`` and a new value
#: would allow a retried close to post a second closing journal.
CLOSE_IDEMPOTENCY_NAMESPACE = uuid.UUID("6f1a8e3c-2b4d-4f7e-9a1b-3c5d7e9f0a2b")

#: Base key for the year-end advisory lock.  Disjoint from JE reference
#: allocation (7_431_000_002) and invoice numbering (7_431_100_000).
YEAR_END_LOCK_KEY_BASE = 7_431_200_000

#: Roles allowed to close or reopen a fiscal year.
CLOSE_APPROVER_ROLES = ("owner", "admin")


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class YearEndError(Exception):
    """Base exception for year-end close/reopen errors."""

    def __init__(
        self,
        message: str,
        status_code: int = 400,
        error_type: str = "year_end_error",
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


class YearEndNotFoundError(YearEndError):
    """The fiscal-year close row does not exist."""

    def __init__(
        self,
        message: str,
        status_code: int = 404,
        error_type: str = "year_end_not_found",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class YearEndValidationError(YearEndError):
    """Invalid input or invalid fiscal/filing-period configuration."""

    def __init__(
        self,
        message: str,
        status_code: int = 422,
        error_type: str = "year_end_invalid",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class YearEndStateError(YearEndError):
    """The close is not in a state that permits the requested action."""

    def __init__(
        self,
        message: str,
        status_code: int = 409,
        error_type: str = "invalid_close_state",
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


class YearEndBlockedError(YearEndError):
    """One or more blocking review checks failed."""

    def __init__(
        self,
        message: str = "The fiscal year close is blocked by failed review checks",
        blockers: Optional[list[str]] = None,
        status_code: int = 409,
        error_type: str = "close_blocked",
    ) -> None:
        self.blockers = list(blockers or [])
        super().__init__(message, status_code=status_code, error_type=error_type)


class YearEndApprovalRequiredError(YearEndError):
    """A second distinct owner/admin must approve the pending request."""

    def __init__(
        self,
        message: str = "A second owner/admin approval is required",
        approval_request_id: Optional[uuid.UUID] = None,
        status_code: int = 409,
        error_type: str = "approval_required",
    ) -> None:
        self.approval_request_id = approval_request_id
        super().__init__(message, status_code=status_code, error_type=error_type)


class YearEndAuthorizationError(YearEndError):
    """The actor may not perform this year-end action."""

    def __init__(
        self,
        message: str = "Forbidden",
        error_type: str = "forbidden",
        status_code: int = 403,
    ) -> None:
        super().__init__(message, status_code=status_code, error_type=error_type)


# ---------------------------------------------------------------------------
# Pure helpers and value objects
# ---------------------------------------------------------------------------

@dataclass
class ClosingPosting:
    """One leg of the closing journal."""

    account_id: uuid.UUID
    debit_amount: int
    credit_amount: int
    description: str = ""


@dataclass
class ClosingJournalLines:
    """The complete closing journal for one fiscal year."""

    net_profit_minor: int
    postings: list[ClosingPosting] = field(default_factory=list)

    @property
    def is_zero(self) -> bool:
        """True when there is nothing to post (zero net and no balances)."""
        return not self.postings


def build_closing_journal_lines(
    pl_balances: Mapping[uuid.UUID, int],
    retained_earnings_account_id: uuid.UUID,
) -> ClosingJournalLines:
    """Build the contra-safe closing journal from P&L signed balances.

    ``pl_balances`` maps each Revenue/Expense account (including DirectCost
    and contra accounts) to its DEBIT-positive signed net balance
    (debit - credit).  Every non-zero balance is closed by posting the
    opposite side, regardless of the account's normal side:

    * balance > 0 (debit balance) -> credit the balance;
    * balance < 0 (credit balance) -> debit ``-balance``;
    * balance == 0 -> omitted.

    ``net_profit_minor`` is credit-positive (``-sum(pl_balances.values())``)
    and is posted to retained earnings (credit profit, debit loss).  The
    resulting lines are always balanced and contain no zero-amount lines.
    """
    postings: list[ClosingPosting] = []
    total_debits = 0
    total_credits = 0

    for account_id in sorted(pl_balances, key=str):
        balance = pl_balances[account_id]
        if balance > 0:
            postings.append(
                ClosingPosting(
                    account_id=account_id,
                    debit_amount=0,
                    credit_amount=balance,
                )
            )
            total_credits += balance
        elif balance < 0:
            amount = -balance
            postings.append(
                ClosingPosting(
                    account_id=account_id,
                    debit_amount=amount,
                    credit_amount=0,
                )
            )
            total_debits += amount

    net_profit_minor = -sum(pl_balances.values())

    if net_profit_minor > 0:
        postings.append(
            ClosingPosting(
                account_id=retained_earnings_account_id,
                debit_amount=0,
                credit_amount=net_profit_minor,
            )
        )
        total_credits += net_profit_minor
    elif net_profit_minor < 0:
        amount = -net_profit_minor
        postings.append(
            ClosingPosting(
                account_id=retained_earnings_account_id,
                debit_amount=amount,
                credit_amount=0,
            )
        )
        total_debits += amount

    if total_debits != total_credits:
        raise ValueError(
            f"closing journal is unbalanced: debits {total_debits} != "
            f"credits {total_credits}"
        )

    return ClosingJournalLines(
        net_profit_minor=int(net_profit_minor),
        postings=postings,
    )


def needs_second_approval(
    dual_approval_enabled: bool,
    other_owner_admin_count: int,
) -> bool:
    """True when dual approval is enabled and another owner/admin exists."""
    return bool(dual_approval_enabled) and other_owner_admin_count > 0


def close_idempotency_key(close_id: uuid.UUID) -> uuid.UUID:
    """Deterministic idempotency key for a close row's closing journal."""
    return uuid.uuid5(CLOSE_IDEMPOTENCY_NAMESPACE, str(close_id))


def year_end_lock_key(entity_id: uuid.UUID, fiscal_year_end: date) -> int:
    """Deterministic per-entity/per-year advisory lock key."""
    digest = hashlib.sha256(
        f"{entity_id}:{fiscal_year_end.isoformat()}".encode()
    ).digest()
    offset = int.from_bytes(digest[:4], "big") % 1_000_000_000
    return YEAR_END_LOCK_KEY_BASE + offset


def _pack_hash_from_build(pack_files, close) -> Optional[str]:
    """SHA-256 of the built ``accounts-pack.zip``, else the manifest JSON.

    Never raises: an unhashable pack must not block a close.
    """
    try:
        from src.services.year_end_pack_service import (
            PACK_ZIP_FILE,
            manifest_bytes,
        )

        for row in pack_files or []:
            if getattr(row, "filename", None) != PACK_ZIP_FILE:
                continue
            content = getattr(row, "content", None)
            if content is not None:
                return hashlib.sha256(content).hexdigest()
        if getattr(close, "pack_manifest", None) is not None:
            return hashlib.sha256(
                manifest_bytes(close.pack_manifest)
            ).hexdigest()
    except Exception:
        return None
    return None


async def _pack_hash_for_reopen(db: AsyncSession, close) -> Optional[str]:
    """SHA-256 from the superseded zip/manifest, or None when absent."""
    try:
        from src.services.year_end_pack_service import (
            PACK_ZIP_FILE,
            manifest_bytes,
        )

        stmt = (
            select(YearEndPackFile)
            .where(
                YearEndPackFile.close_id == close.id,
                YearEndPackFile.filename == PACK_ZIP_FILE,
            )
            .limit(1)
        )
        row = (await db.execute(stmt)).scalar_one_or_none()
        if row is not None:
            content = getattr(row, "content", None)
            if content is not None:
                return hashlib.sha256(content).hexdigest()
            sha = getattr(row, "sha256", None)
            if isinstance(sha, str) and len(sha) == 64:
                return sha
        if getattr(close, "pack_manifest", None) is not None:
            return hashlib.sha256(
                manifest_bytes(close.pack_manifest)
            ).hexdigest()
    except Exception:
        return None
    return None


@dataclass
class ReviewCheck:
    """One result of the pre-close review."""

    key: str
    severity: str
    ok: bool
    message: str

    def __post_init__(self) -> None:
        if self.severity not in ("blocking", "warning"):
            raise ValueError(
                f"severity must be 'blocking' or 'warning', got {self.severity!r}"
            )


@dataclass
class ReviewResult:
    """The full review of a fiscal-year close."""

    close_id: uuid.UUID
    checks: list[ReviewCheck]

    @property
    def blocking(self) -> list[ReviewCheck]:
        """Failed blocking checks."""
        return [
            c for c in self.checks if c.severity == "blocking" and not c.ok
        ]

    @property
    def warnings(self) -> list[ReviewCheck]:
        """Failed warning checks."""
        return [
            c for c in self.checks if c.severity == "warning" and not c.ok
        ]

    @property
    def ok(self) -> bool:
        """True when no blocking check failed."""
        return not self.blocking


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------

class YearEndCloseService:
    """Stateless year-end close/reopen lifecycle service."""

    # ------------------------------------------------------------------
    # Lookup
    # ------------------------------------------------------------------

    @staticmethod
    async def get_close(
        db: AsyncSession, close_id: uuid.UUID
    ) -> FiscalYearClose:
        """Return the close row or raise :class:`YearEndNotFoundError`."""
        close = await db.get(FiscalYearClose, close_id)
        if close is None:
            raise YearEndNotFoundError(
                f"fiscal year close {close_id} not found"
            )
        return close

    @staticmethod
    async def list_periods(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> list[FiscalYearClose]:
        """List an entity's closes, latest fiscal year end first."""
        stmt = (
            select(FiscalYearClose)
            .where(FiscalYearClose.entity_id == entity_id)
            .order_by(FiscalYearClose.fiscal_year_end.desc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Open / review
    # ------------------------------------------------------------------

    @staticmethod
    async def open_period(
        db: AsyncSession,
        entity_id: uuid.UUID,
        year_ending: date,
    ) -> FiscalYearClose:
        """Open (or return the active) close for the period ending ``year_ending``."""
        entity = await db.get(Entity, entity_id)
        if entity is None:
            raise YearEndValidationError(f"entity {entity_id} not found")

        try:
            start, end = FiscalYearService.derive_accounting_period(
                entity.fiscal_year_start, year_ending
            )
        except FiscalYearError as exc:
            raise YearEndValidationError(exc.message) from None

        existing_stmt = (
            select(FiscalYearClose)
            .where(
                FiscalYearClose.entity_id == entity_id,
                FiscalYearClose.fiscal_year_end == end,
                FiscalYearClose.status != "reopened",
            )
            .limit(1)
        )
        existing = (await db.execute(existing_stmt)).scalar_one_or_none()
        if existing is not None:
            return existing

        max_stmt = select(func.max(FiscalYearClose.pack_version)).where(
            FiscalYearClose.entity_id == entity_id,
            FiscalYearClose.fiscal_year_end == end,
        )
        max_version = (await db.execute(max_stmt)).scalar_one_or_none()
        next_version = 1 if max_version is None else int(max_version) + 1

        close = FiscalYearClose(
            entity_id=entity_id,
            fiscal_year_start=start,
            fiscal_year_end=end,
            status="open",
            pack_version=next_version,
        )
        db.add(close)
        await db.commit()
        await db.refresh(close)
        return close

    @staticmethod
    async def review_period(
        db: AsyncSession, close_id: uuid.UUID
    ) -> ReviewResult:
        """Run the pre-close review, moving an open close to review."""
        close = await YearEndCloseService.get_close(db, close_id)
        if close.status not in ("open", "review"):
            raise YearEndStateError(
                f"fiscal year close {close_id} cannot be reviewed in status "
                f"{close.status!r}"
            )
        if close.status == "open":
            close.status = "review"
            await db.commit()
            await db.refresh(close)

        checks = await YearEndCloseService._run_review_checks(db, close)
        return ReviewResult(close_id=close.id, checks=checks)

    # ------------------------------------------------------------------
    # Close
    # ------------------------------------------------------------------

    @staticmethod
    async def close_period(
        db: AsyncSession,
        close_id: uuid.UUID,
        actor,
    ) -> FiscalYearClose:
        """Close a fiscal year: approve, verify, post closing journal, lock."""
        initial = await YearEndCloseService.get_close(db, close_id)
        await YearEndCloseService._acquire_year_end_lock(
            db, initial.entity_id, initial.fiscal_year_end
        )
        close = await db.get(
            FiscalYearClose,
            close_id,
            populate_existing=True,
            with_for_update=True,
        )
        if close is None:
            raise YearEndNotFoundError(close_id)
        if close.status not in ("open", "review"):
            raise YearEndStateError(
                f"fiscal year close {close_id} cannot be closed in status "
                f"{close.status!r}"
            )

        entity = await db.get(Entity, close.entity_id)
        if entity is None:
            raise YearEndValidationError(
                f"entity {close.entity_id} for close {close_id} not found"
            )

        YearEndCloseService._authorize_actor(actor)

        approval_undo = await YearEndCloseService._ensure_approval(
            db,
            close,
            actor,
            action="close",
            reason_text=(
                f"Year-end close {close.fiscal_year_start.isoformat()} to "
                f"{close.fiscal_year_end.isoformat()}"
            ),
        )

        review = ReviewResult(
            close_id=close.id,
            checks=await YearEndCloseService._run_review_checks(db, close),
        )
        if review.blocking:
            blockers = [check.message for check in review.blocking]
            # Discard any uncommitted approval changes made above (a single
            # approval request, or a second approver's pending decision) so a
            # blocked close leaves no partial state behind.
            await YearEndCloseService._undo_approval_mutation(
                db, close, approval_undo
            )
            raise YearEndBlockedError(blockers=blockers)

        try:
            retained = await FiscalYearService.resolve_retained_earnings_account(
                db, close.entity_id, close.retained_earnings_account_id
            )
        except FiscalYearError as exc:
            raise YearEndValidationError(exc.message) from None
        close.retained_earnings_account_id = retained.id

        pl_balances = await YearEndCloseService._pl_signed_balances(
            db, close.entity_id, close.fiscal_year_end
        )
        lines = build_closing_journal_lines(pl_balances, retained.id)
        retained_before = await YearEndCloseService._credit_positive_balance(
            db, close.entity_id, retained.id, close.fiscal_year_end
        )

        close.status = "closing"
        await db.flush()

        try:
            if lines.postings:
                data = TransactionCreate(
                    description=(
                        f"Year-end close "
                        f"{close.fiscal_year_start.isoformat()} to "
                        f"{close.fiscal_year_end.isoformat()}"
                    ),
                    effective_date=close.fiscal_year_end,
                    idempotency_key=close_idempotency_key(close.id),
                    postings=[
                        PostingCreate(
                            account_id=posting.account_id,
                            debit_amount=posting.debit_amount,
                            credit_amount=posting.credit_amount,
                            description="Year-end close",
                        )
                        for posting in lines.postings
                    ],
                )
                tx = await TransactionService.create_transaction(
                    db,
                    data,
                    entity_id=close.entity_id,
                    commit=False,
                )
                close.closing_journal_id = tx.id
                await db.flush()
                await TransactionService.post_transaction(
                    db,
                    tx.id,
                    entity_id=close.entity_id,
                    commit=False,
                    close_id=close.id,
                )
            else:
                close.closing_journal_id = None

            close.net_profit_minor = lines.net_profit_minor

            # ---- Verification (same query helpers) ----
            after_pl = await YearEndCloseService._pl_signed_balances(
                db, close.entity_id, close.fiscal_year_end
            )
            non_zero = {
                account_id: balance
                for account_id, balance in after_pl.items()
                if balance != 0
            }
            if non_zero:
                raise YearEndStateError(
                    "closing journal did not zero every Revenue/Expense "
                    f"account: {non_zero}"
                )

            retained_after = await YearEndCloseService._credit_positive_balance(
                db, close.entity_id, retained.id, close.fiscal_year_end
            )
            if retained_after - retained_before != lines.net_profit_minor:
                raise YearEndStateError(
                    "retained earnings movement "
                    f"{retained_after - retained_before} does not equal net "
                    f"profit {lines.net_profit_minor}"
                )

            total_debits, total_credits = (
                await YearEndCloseService._trial_balance_totals(
                    db, close.entity_id, close.fiscal_year_end
                )
            )
            if total_debits != total_credits:
                raise YearEndStateError(
                    f"trial balance is unbalanced after close: debits "
                    f"{total_debits} != credits {total_credits}"
                )

            lock = await db.get(PeriodLock, close.entity_id)
            if lock is None:
                lock = PeriodLock(entity_id=close.entity_id)
                db.add(lock)
            lock.locked_through = close.fiscal_year_end
            lock.close_id = close.id

            close.status = "closed"
            close.closed_at = datetime.now(timezone.utc)
            close.closed_by = actor.id
            # The current year must already count as closed when the pack is
            # built (filing-period provisional status and prior-close lookup),
            # but the close and its pack still commit atomically below.
            await db.flush()

            from src.services.year_end_pack_service import YearEndPackService

            pack_files = await YearEndPackService.build_pack(db, close, entity)
            await db.flush()

            pack_hash = _pack_hash_from_build(pack_files, close)
            manifest_version = None
            if getattr(close, "pack_manifest", None) is not None:
                manifest_version = close.pack_manifest.get("pack_version")
            if manifest_version is None:
                manifest_version = close.pack_version

            db.add(
                YearEndAuditEvent(
                    close_id=close.id,
                    entity_id=close.entity_id,
                    actor_id=actor.id,
                    action="pack_generated",
                    period_start=close.fiscal_year_start,
                    period_end=close.fiscal_year_end,
                    pack_version=close.pack_version,
                    pack_hash=pack_hash,
                    reason=None,
                    details={"manifest_pack_version": manifest_version},
                )
            )
            db.add(
                YearEndAuditEvent(
                    close_id=close.id,
                    entity_id=close.entity_id,
                    actor_id=actor.id,
                    action="close",
                    period_start=close.fiscal_year_start,
                    period_end=close.fiscal_year_end,
                    pack_version=close.pack_version,
                    pack_hash=pack_hash,
                    reason=None,
                    details={
                        "closing_journal_id": (
                            str(close.closing_journal_id)
                            if close.closing_journal_id is not None
                            else None
                        ),
                        "net_profit_minor": int(close.net_profit_minor or 0),
                    },
                )
            )
            await db.flush()
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        await db.refresh(close)
        return close

    # ------------------------------------------------------------------
    # Reopen
    # ------------------------------------------------------------------

    @staticmethod
    async def reopen_period(
        db: AsyncSession,
        close_id: uuid.UUID,
        actor,
        reason: str,
    ) -> FiscalYearClose:
        """Reopen a closed fiscal year, reversing its closing journal."""
        stripped_reason = (reason or "").strip()
        if not stripped_reason:
            raise YearEndValidationError(
                "a non-empty reason is required to reopen a fiscal year"
            )

        initial = await YearEndCloseService.get_close(db, close_id)
        await YearEndCloseService._acquire_year_end_lock(
            db, initial.entity_id, initial.fiscal_year_end
        )
        close = await db.get(
            FiscalYearClose,
            close_id,
            populate_existing=True,
            with_for_update=True,
        )
        if close is None:
            raise YearEndNotFoundError(close_id)
        if close.status != "closed":
            raise YearEndStateError(
                f"fiscal year close {close_id} cannot be reopened in status "
                f"{close.status!r}"
            )

        entity = await db.get(Entity, close.entity_id)
        if entity is None:
            raise YearEndValidationError(
                f"entity {close.entity_id} for close {close_id} not found"
            )

        YearEndCloseService._authorize_actor(actor)

        later_stmt = (
            select(FiscalYearClose.id)
            .where(
                FiscalYearClose.entity_id == close.entity_id,
                FiscalYearClose.fiscal_year_end > close.fiscal_year_end,
                FiscalYearClose.status != "reopened",
            )
            .limit(1)
        )
        if (await db.execute(later_stmt)).scalar_one_or_none() is not None:
            raise YearEndStateError(
                "a later fiscal year exists; reopen the latest closed year "
                "first"
            )

        await YearEndCloseService._ensure_approval(
            db,
            close,
            actor,
            action="reopen",
            reason_text=(
                f"Year-end reopen {close.fiscal_year_start.isoformat()} to "
                f"{close.fiscal_year_end.isoformat()}: {stripped_reason}"
            ),
        )

        try:
            if close.closing_journal_id is not None:
                reversing = await TransactionService.reverse_transaction(
                    db,
                    close.closing_journal_id,
                    entity_id=close.entity_id,
                    effective_date=close.fiscal_year_end,
                    commit=False,
                    close_id=close.id,
                )
                close.reversal_journal_id = reversing.id

            prior_stmt = (
                select(FiscalYearClose)
                .where(
                    FiscalYearClose.entity_id == close.entity_id,
                    FiscalYearClose.fiscal_year_end < close.fiscal_year_end,
                    FiscalYearClose.status == "closed",
                )
                .order_by(FiscalYearClose.fiscal_year_end.desc())
                .limit(1)
            )
            prior = (await db.execute(prior_stmt)).scalar_one_or_none()

            lock = await db.get(PeriodLock, close.entity_id)
            if lock is None:
                lock = PeriodLock(entity_id=close.entity_id)
                db.add(lock)
            lock.locked_through = prior.fiscal_year_end if prior else None
            lock.close_id = prior.id if prior else None

            now = datetime.now(timezone.utc)
            close.pack_superseded_at = now
            close.status = "reopened"
            close.reopened_at = now
            close.reopened_by = actor.id
            close.reopen_reason = stripped_reason
            pack_hash = await _pack_hash_for_reopen(db, close)
            db.add(
                YearEndAuditEvent(
                    close_id=close.id,
                    entity_id=close.entity_id,
                    actor_id=actor.id,
                    action="reopen",
                    period_start=close.fiscal_year_start,
                    period_end=close.fiscal_year_end,
                    pack_version=close.pack_version,
                    pack_hash=pack_hash,
                    reason=stripped_reason,
                    details={
                        "reversal_journal_id": (
                            str(close.reversal_journal_id)
                            if close.reversal_journal_id is not None
                            else None
                        )
                    },
                )
            )
            await db.commit()
        except Exception:
            await db.rollback()
            raise

        await db.refresh(close)
        return close

    # ------------------------------------------------------------------
    # Approval policy
    # ------------------------------------------------------------------

    @staticmethod
    def _authorize_actor(actor) -> None:
        role = getattr(actor, "role", None)
        if role not in CLOSE_APPROVER_ROLES:
            raise YearEndAuthorizationError(
                "year-end close and reopen require an owner or admin role",
                error_type="forbidden",
            )

    @staticmethod
    def _request_matches_action(
        request: ApprovalRequest, action: str
    ) -> bool:
        """Whether an existing approval request belongs to this action.

        ``close.approval_request_id`` is a single link reused by close and
        reopen; a close's approved request must not silently authorise a
        reopen (and vice versa), so match the descriptive reason prefix.
        """
        prefix = "Year-end close " if action == "close" else "Year-end reopen "
        return (request.reason or "").startswith(prefix)

    @staticmethod
    async def _ensure_approval(
        db: AsyncSession,
        close: FiscalYearClose,
        actor,
        *,
        action: str,
        reason_text: str,
    ) -> Optional[dict]:
        """Enforce the owner/admin approval policy before the action.

        Returns an in-memory undo record for uncommitted approval changes
        (so a blocked close can discard them without rolling back the
        caller's whole session); ``None`` when nothing needs undoing.
        """
        YearEndCloseService._authorize_actor(actor)

        settings = await ApprovalService.load_settings(db)
        other_stmt = (
            select(func.count())
            .select_from(User)
            .where(
                User.is_active.is_(True),
                User.role.in_(CLOSE_APPROVER_ROLES),
                User.id != actor.id,
            )
        )
        other_count = int((await db.execute(other_stmt)).scalar_one())
        second = needs_second_approval(
            bool(settings.dual_approval_enabled), other_count
        )

        request = None
        if close.approval_request_id is not None:
            req_stmt = (
                select(ApprovalRequest)
                .where(ApprovalRequest.id == close.approval_request_id)
                .options(selectinload(ApprovalRequest.steps))
            )
            candidate = (await db.execute(req_stmt)).scalar_one_or_none()
            if candidate is not None and YearEndCloseService._request_matches_action(
                candidate, action
            ):
                request = candidate

        if request is not None:
            if request.status == "approved":
                return None
            if request.status == "pending":
                if actor.id == request.requested_by:
                    raise YearEndAuthorizationError(
                        "a second distinct owner or admin must approve this "
                        "year-end action",
                        error_type="second_approver_required",
                    )
                step = next(
                    (
                        s
                        for s in request.steps
                        if s.level == request.current_level
                        and s.status == "pending"
                    ),
                    None,
                )
                if step is None:
                    step = next(
                        (s for s in request.steps if s.status == "pending"),
                        None,
                    )
                if step is None:
                    raise YearEndStateError(
                        f"approval request {request.id} has no pending step"
                    )
                step_previous = (
                    step.status,
                    step.approver_id,
                    step.comment,
                    step.decided_at,
                )
                request_previous_status = request.status
                now = datetime.now(timezone.utc)
                step.status = "approved"
                step.approver_id = actor.id
                step.decided_at = now
                request.status = "approved"
                await db.flush()
                return {
                    "kind": "approved_existing",
                    "step": step,
                    "step_previous": step_previous,
                    "request": request,
                    "request_previous_status": request_previous_status,
                }
            raise YearEndStateError(
                f"approval request {request.id} has unexpected status "
                f"{request.status!r}"
            )

        previous_close_approval_id = close.approval_request_id
        now = datetime.now(timezone.utc)
        request = ApprovalRequest(
            transaction_id=None,
            invoice_id=None,
            vat_return_id=None,
            status="pending" if second else "approved",
            requested_by=actor.id,
            current_level=2 if second else 1,
            total_levels=2 if second else 1,
            reason=reason_text,
            threshold_amount=0,
            approval_mode="dual" if second else "single",
            solo_approver=(not second) and other_count == 0,
        )
        db.add(request)
        await db.flush()

        steps = [
            ApprovalStep(
                approval_request_id=request.id,
                level=1,
                status="approved",
                approver_id=actor.id,
                comment=None,
                decided_at=now,
            )
        ]
        if second:
            steps.append(
                ApprovalStep(
                    approval_request_id=request.id,
                    level=2,
                    status="pending",
                    approver_id=None,
                    comment=None,
                    decided_at=None,
                )
            )
        for step in steps:
            db.add(step)
        await db.flush()

        close.approval_request_id = request.id
        if second:
            request_id = request.id
            await db.commit()
            raise YearEndApprovalRequiredError(
                f"year-end {action} requires a second distinct owner or "
                f"admin approval",
                approval_request_id=request_id,
            )
        return {
            "kind": "created_single",
            "request": request,
            "steps": steps,
            "previous_close_approval_id": previous_close_approval_id,
        }

    @staticmethod
    async def _undo_approval_mutation(
        db: AsyncSession,
        close: FiscalYearClose,
        undo: Optional[dict],
    ) -> None:
        """Revert uncommitted approval changes made before a blocked review."""
        if not undo:
            return
        if undo["kind"] == "created_single":
            for step in undo["steps"]:
                await db.delete(step)
            await db.flush()
            await db.delete(undo["request"])
            close.approval_request_id = undo["previous_close_approval_id"]
            await db.flush()
        elif undo["kind"] == "approved_existing":
            step = undo["step"]
            (
                step.status,
                step.approver_id,
                step.comment,
                step.decided_at,
            ) = undo["step_previous"]
            undo["request"].status = undo["request_previous_status"]
            await db.flush()

    # ------------------------------------------------------------------
    # Review checks
    # ------------------------------------------------------------------

    @staticmethod
    async def _run_review_checks(
        db: AsyncSession, close: FiscalYearClose
    ) -> list[ReviewCheck]:
        entity = await db.get(Entity, close.entity_id)
        if entity is None:
            raise YearEndValidationError(
                f"entity {close.entity_id} for close {close.id} not found"
            )

        start = close.fiscal_year_start
        end = close.fiscal_year_end
        entity_id = close.entity_id
        checks: list[ReviewCheck] = []

        # ---- draft_journals (blocking) ----
        draft_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(Transaction)
                    .where(
                        Transaction.entity_id == entity_id,
                        Transaction.status == "draft",
                        Transaction.effective_date.is_not(None),
                        Transaction.effective_date >= start,
                        Transaction.effective_date <= end,
                    )
                )
            ).scalar_one()
        )
        checks.append(
            ReviewCheck(
                key="draft_journals",
                severity="blocking",
                ok=draft_count == 0,
                message=(
                    "No draft journals dated within the fiscal year"
                    if draft_count == 0
                    else f"{draft_count} draft journal(s) dated within the "
                    "fiscal year must be posted or discarded first"
                ),
            )
        )

        # ---- unposted_documents (warning) ----
        draft_invoice_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(Invoice)
                    .where(
                        Invoice.entity_id == entity_id,
                        Invoice.status == "draft",
                        Invoice.issue_date >= start,
                        Invoice.issue_date <= end,
                    )
                )
            ).scalar_one()
        )
        checks.append(
            ReviewCheck(
                key="unposted_documents",
                severity="warning",
                ok=draft_invoice_count == 0,
                message=(
                    "No draft invoices dated within the fiscal year"
                    if draft_invoice_count == 0
                    else f"{draft_invoice_count} draft invoice(s) dated "
                    "within the fiscal year"
                ),
            )
        )

        # ---- open_reconciliations (warning) ----
        open_recon_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(ReconciliationSession)
                    .join(
                        BankAccount,
                        ReconciliationSession.bank_account_id
                        == BankAccount.id,
                    )
                    .where(
                        BankAccount.entity_id == entity_id,
                        ReconciliationSession.status == "open",
                    )
                )
            ).scalar_one()
        )
        checks.append(
            ReviewCheck(
                key="open_reconciliations",
                severity="warning",
                ok=open_recon_count == 0,
                message=(
                    "No open bank reconciliations"
                    if open_recon_count == 0
                    else f"{open_recon_count} bank reconciliation session(s) "
                    "are still open"
                ),
            )
        )

        # ---- open_vat_periods (warning) ----
        open_vat_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(VatPeriod)
                    .where(
                        VatPeriod.entity_id == entity_id,
                        VatPeriod.status != "closed",
                        VatPeriod.start_date <= end,
                        VatPeriod.end_date >= start,
                    )
                )
            ).scalar_one()
        )
        checks.append(
            ReviewCheck(
                key="open_vat_periods",
                severity="warning",
                ok=open_vat_count == 0,
                message=(
                    "No open VAT periods overlap the fiscal year"
                    if open_vat_count == 0
                    else f"{open_vat_count} open VAT period(s) overlap the "
                    "fiscal year"
                ),
            )
        )

        # ---- migration_batch (blocking) ----
        staged_batch_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(MigrationBatch)
                    .where(
                        MigrationBatch.entity_id == entity_id,
                        MigrationBatch.status == "staged",
                    )
                )
            ).scalar_one()
        )
        checks.append(
            ReviewCheck(
                key="migration_batch",
                severity="blocking",
                ok=staged_batch_count == 0,
                message=(
                    "No staged migration batches"
                    if staged_batch_count == 0
                    else f"{staged_batch_count} staged migration batch(es) "
                    "must be committed or rolled back first"
                ),
            )
        )

        # ---- prior_year (blocking) ----
        bad_prior_closes = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(FiscalYearClose)
                    .where(
                        FiscalYearClose.entity_id == entity_id,
                        FiscalYearClose.fiscal_year_end < end,
                        FiscalYearClose.status != "closed",
                    )
                )
            ).scalar_one()
        )
        coalesced_date = func.coalesce(
            Transaction.effective_date, func.date(Transaction.recorded_at)
        )
        prior_pl_postings = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(Posting)
                    .join(Transaction, Posting.transaction_id == Transaction.id)
                    .join(Account, Posting.account_id == Account.id)
                    .where(
                        Transaction.entity_id == entity_id,
                        Transaction.status.in_(("posted", "reversed")),
                        coalesced_date < start,
                        Account.category.in_(("Revenue", "Expense")),
                    )
                )
            ).scalar_one()
        )
        closed_day_before = 0
        if prior_pl_postings > 0:
            closed_day_before = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(FiscalYearClose)
                        .where(
                            FiscalYearClose.entity_id == entity_id,
                            FiscalYearClose.status == "closed",
                            FiscalYearClose.fiscal_year_end
                            == start - timedelta(days=1),
                        )
                    )
                ).scalar_one()
            )
        prior_ok = bad_prior_closes == 0 and (
            prior_pl_postings == 0 or closed_day_before > 0
        )
        if bad_prior_closes:
            prior_message = (
                f"{bad_prior_closes} earlier fiscal year close(s) are not "
                "closed"
            )
        elif prior_pl_postings > 0 and closed_day_before == 0:
            prior_message = (
                "posted Revenue/Expense activity exists before the fiscal "
                "year start but no closed prior fiscal year ends on "
                f"{(start - timedelta(days=1)).isoformat()}"
            )
        else:
            prior_message = "Prior fiscal years are closed or have no activity"
        checks.append(
            ReviewCheck(
                key="prior_year",
                severity="blocking",
                ok=prior_ok,
                message=prior_message,
            )
        )

        # ---- retained_earnings (blocking) ----
        try:
            await FiscalYearService.resolve_retained_earnings_account(
                db, entity_id, close.retained_earnings_account_id
            )
            retained_ok = True
            retained_message = "Retained earnings account resolved"
        except FiscalYearError as exc:
            retained_ok = False
            retained_message = exc.message
        checks.append(
            ReviewCheck(
                key="retained_earnings",
                severity="blocking",
                ok=retained_ok,
                message=retained_message,
            )
        )

        # ---- filing_period (blocking) ----
        periods = list(
            (
                await db.execute(
                    select(FilingPeriod).where(
                        FilingPeriod.entity_id == entity_id
                    )
                )
            ).scalars().all()
        )
        valid_periods: list[FilingPeriod] = []
        invalid_messages: list[str] = []
        for period in periods:
            try:
                FiscalYearService.validate_filing_period(
                    period.regime, period.start_date, period.end_date
                )
                valid_periods.append(period)
            except FiscalYearError as exc:
                invalid_messages.append(f"{period.regime}: {exc.message}")

        legal_type = (entity.legal_type or "").strip().lower()
        jurisdiction = (entity.jurisdiction or "").strip().upper()
        required_regime: Optional[str] = None
        requirement_text = "at least one valid filing period"
        if jurisdiction == "GB" and legal_type == "limited_company":
            required_regime = "uk_ct"
            requirement_text = "a valid uk_ct filing period"
        elif jurisdiction == "GB" and legal_type in ("sole_trader", "partnership"):
            required_regime = "uk_income_tax"
            requirement_text = "a valid uk_income_tax filing period"

        if required_regime is not None:
            matched = [
                p
                for p in valid_periods
                if (p.regime or "").strip().lower() == required_regime
            ]
        else:
            matched = valid_periods

        if invalid_messages:
            filing_ok = False
            filing_message = (
                "Invalid filing period(s): " + "; ".join(invalid_messages)
            )
        elif not matched:
            filing_ok = False
            filing_message = (
                f"No {requirement_text} found for this entity"
                if periods
                else f"No filing period recorded; {requirement_text} is required"
            )
        else:
            filing_ok = True
            filing_message = f"{len(matched)} valid filing period(s)"
        checks.append(
            ReviewCheck(
                key="filing_period",
                severity="blocking",
                ok=filing_ok,
                message=filing_message,
            )
        )

        # ---- fx_revaluation (warning) ----
        foreign_tx_count = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(Transaction)
                    .where(
                        Transaction.entity_id == entity_id,
                        Transaction.status.in_(("posted", "reversed")),
                        coalesced_date >= start,
                        coalesced_date <= end,
                        func.upper(Transaction.currency)
                        != (entity.currency or "").upper(),
                    )
                )
            ).scalar_one()
        )
        checks.append(
            ReviewCheck(
                key="fx_revaluation",
                severity="warning",
                ok=foreign_tx_count == 0,
                message=(
                    "No foreign-currency transactions in the fiscal year"
                    if foreign_tx_count == 0
                    else f"{foreign_tx_count} foreign-currency transaction(s) "
                    "in the fiscal year may need revaluation"
                ),
            )
        )

        # ---- bank_reconciliation (warning) ----
        active_banks = list(
            (
                await db.execute(
                    select(BankAccount).where(
                        BankAccount.entity_id == entity_id,
                        BankAccount.is_active.is_(True),
                    )
                )
            ).scalars().all()
        )
        unreconciled_banks: list[str] = []
        for bank in active_banks:
            closed_count = int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(ReconciliationSession)
                        .where(
                            ReconciliationSession.bank_account_id == bank.id,
                            ReconciliationSession.status == "closed",
                            ReconciliationSession.end_date >= end,
                        )
                    )
                ).scalar_one()
            )
            if closed_count == 0:
                unreconciled_banks.append(bank.name or str(bank.id))
        bank_ok = not unreconciled_banks
        checks.append(
            ReviewCheck(
                key="bank_reconciliation",
                severity="warning",
                ok=bank_ok,
                message=(
                    "No active bank accounts requiring reconciliation"
                    if not active_banks
                    else "All active bank accounts reconciled through year end"
                    if bank_ok
                    else "No closed bank reconciliation through year end for: "
                    + ", ".join(unreconciled_banks)
                ),
            )
        )

        return checks

    # ------------------------------------------------------------------
    # Accounting query helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _pl_signed_balances(
        db: AsyncSession,
        entity_id: uuid.UUID,
        through_date: date,
    ) -> dict[uuid.UUID, int]:
        """Signed (debit - credit) P&L balances up to ``through_date``."""
        coalesced_date = func.coalesce(
            Transaction.effective_date, func.date(Transaction.recorded_at)
        )
        stmt = (
            select(
                Account.id,
                func.sum(Posting.debit_amount - Posting.credit_amount),
            )
            .select_from(Account)
            .join(Posting, Posting.account_id == Account.id)
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced_date <= through_date,
                Account.category.in_(("Revenue", "Expense")),
            )
            .group_by(Account.id)
        )
        rows = (await db.execute(stmt)).all()
        return {account_id: int(total or 0) for account_id, total in rows}

    @staticmethod
    async def _credit_positive_balance(
        db: AsyncSession,
        entity_id: uuid.UUID,
        account_id: uuid.UUID,
        through_date: date,
    ) -> int:
        """Credit-positive balance (credit - debit) for one account."""
        coalesced_date = func.coalesce(
            Transaction.effective_date, func.date(Transaction.recorded_at)
        )
        stmt = (
            select(
                func.coalesce(
                    func.sum(Posting.credit_amount - Posting.debit_amount), 0
                )
            )
            .select_from(Posting)
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.entity_id == entity_id,
                Posting.account_id == account_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced_date <= through_date,
            )
        )
        return int((await db.execute(stmt)).scalar_one() or 0)

    @staticmethod
    async def _trial_balance_totals(
        db: AsyncSession,
        entity_id: uuid.UUID,
        through_date: date,
    ) -> tuple[int, int]:
        """Total debits and credits posted/reversed up to ``through_date``."""
        coalesced_date = func.coalesce(
            Transaction.effective_date, func.date(Transaction.recorded_at)
        )
        stmt = (
            select(
                func.coalesce(func.sum(Posting.debit_amount), 0),
                func.coalesce(func.sum(Posting.credit_amount), 0),
            )
            .select_from(Posting)
            .join(Transaction, Posting.transaction_id == Transaction.id)
            .where(
                Transaction.entity_id == entity_id,
                Transaction.status.in_(("posted", "reversed")),
                coalesced_date <= through_date,
            )
        )
        row = (await db.execute(stmt)).one()
        return int(row[0] or 0), int(row[1] or 0)

    @staticmethod
    async def _acquire_year_end_lock(
        db: AsyncSession,
        entity_id: uuid.UUID,
        fiscal_year_end: date,
    ) -> None:
        """Take the PostgreSQL transaction-scoped advisory lock (no-op elsewhere)."""
        bind = getattr(db, "bind", None)
        dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
        if dialect_name != "postgresql":
            return
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": year_end_lock_key(entity_id, fiscal_year_end)},
        )
