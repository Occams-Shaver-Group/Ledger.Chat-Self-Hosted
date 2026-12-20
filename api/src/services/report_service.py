"""Business logic for Core Financial Reports — ReportService — Module 8.

Implements a 5-stage report engine:
  1. Validate parameters (period, format, comparison)
  2. Query transactions/postings for the date range
  3. Group by account category, compute totals, period comparison
  4. Apply accounting rules (subtotals, P&L structure, BS equation)
  5. Format output (JSON dict with sections)

Reports:
  - run_pl: Profit & Loss (Revenue - Direct Costs = Gross Profit - Expenses = Net Profit)
  - run_bs: Balance Sheet (Current Assets + Fixed Assets = Current Liab + LT Liab + Equity)
  - run_tb: Trial Balance (total debits == total credits)
  - run_ar_aging: Aged AR by 30-60-90-90+ buckets from unpaid invoices
  - run_ap_aging: Aged AP by 30-60-90-90+ buckets from unpaid expense transactions
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from pydantic import EmailStr, TypeAdapter, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity, VALID_ACCOUNTING_BASES, VALID_FRAMEWORKS
from src.models.invoice import Invoice
from src.models.migration import OpeningItem
from src.models.report import ReportTemplate, ScheduledReport
from src.models.transaction import Posting, Transaction
from src.services.report_presentation import labels_for
from src.validators.report import (
    AgedAPLine,
    CashBasisDisclosure,
    AgedAPReport,
    AgedARLine,
    AgedARReport,
    AgingBucket,
    BSAccountLine,
    BalanceSheetReport,
    BSSection,
    PnLAccountLine,
    PnLSection,
    ProfitAndLossReport,
    ReportCaveat,
    ReportRunRequest,
    ReportRunResponse,
    ReportTemplateListResponse,
    ReportTemplateResponse,
    ScheduleReportCreate,
    ScheduledReportListResponse,
    ScheduledReportResponse,
    TrialBalanceLine,
    TrialBalanceReport,
)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class ReportServiceError(Exception):
    """Base exception for report service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class ReportTemplateNotFoundError(ReportServiceError):
    """Report template not found."""

    def __init__(self, name: str) -> None:
        super().__init__(f"Report template '{name}' not found", status_code=404)


class ScheduledReportNotFoundError(ReportServiceError):
    """Scheduled report not found."""

    def __init__(self, schedule_id: uuid.UUID) -> None:
        super().__init__(f"Scheduled report '{schedule_id}' not found", status_code=404)


class InvalidReportParameterError(ReportServiceError):
    """Invalid parameter for a report."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"Invalid report parameter: {detail}", status_code=422)


class CashBasisReportUnavailableError(ReportServiceError):
    """A cash-basis statement this book cannot answer — refuse, do not fake.

    F64-1 made the **P&L** available on the settlement view; the balance sheet
    and the aging reports stay refused, because a cash balance sheet omits
    debtors and creditors (its own feature) and an aging measures the unpaid
    trade balance. ``code`` is the machine-readable name the API contract gives
    this refusal.
    """

    code = "cash_basis_reports_unavailable"

    def __init__(self, entity_name: str, report: str = "statement") -> None:
        super().__init__(
            f"Cash-basis {report} is not available: the profit & loss IS "
            "available on the cash settlement view (basis: cash, method: "
            "settlement), but a cash balance sheet omits debtors and creditors "
            "and is its own feature, and an aging report measures the unpaid "
            f"trade balance. The entity '{entity_name}' is set to 'cash'; the "
            "trial balance remains available because it is basis-independent.",
            status_code=409,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _template_to_response(tmpl: ReportTemplate) -> ReportTemplateResponse:
    """Map an ORM ReportTemplate to a ReportTemplateResponse."""
    return ReportTemplateResponse.model_validate(tmpl)


def _schedule_to_response(sched: ScheduledReport) -> ScheduledReportResponse:
    """Map an ORM ScheduledReport to a ScheduledReportResponse."""
    return ScheduledReportResponse.model_validate(sched)


#: One parsed address, using the same ``EmailStr`` the auth validators use so
#: the report door and the login door cannot disagree about what an address
#: is.
_EMAIL_ADDRESS = TypeAdapter(EmailStr)


def validate_report_recipient(recipient_email: Optional[str]) -> Optional[str]:
    """Validate and canonicalise a scheduled report's recipient (M23).

    The recipient was a free string that ``SchedulerService`` handed straight
    to the mailer, so any authenticated user could have P&L or balance-sheet
    data sent to an outside mailbox. Parse it as an address, then apply the
    deployment's allowlist: ``REPORT_RECIPIENT_ALLOWLIST`` is a
    comma-separated list of exact addresses and/or domains (a bare domain
    matches every address at that domain). When the allowlist is unset, the
    deployment owner's address (``API_AUTH_EMAIL``, else ``OWNER_EMAIL``) is
    the only permitted recipient; a deployment with neither configured
    refuses scheduled delivery. This keeps the common self-hosted case
    (mail the owner) working without leaving an open relay.

    Returns the canonical address (or None for "no recipient"); raises
    :class:`InvalidReportParameterError` otherwise.
    """
    if recipient_email is None or not str(recipient_email).strip():
        return None
    try:
        address = str(_EMAIL_ADDRESS.validate_python(str(recipient_email).strip()))
    except ValidationError:
        raise InvalidReportParameterError(
            "recipient_email must be a valid email address"
        )

    allowlist = os.getenv("REPORT_RECIPIENT_ALLOWLIST", "").strip()
    if not allowlist:
        owner = (
            os.getenv("API_AUTH_EMAIL", "").strip()
            or os.getenv("OWNER_EMAIL", "").strip()
        )
        if not owner:
            raise InvalidReportParameterError(
                "scheduled report delivery is not configured: set "
                "REPORT_RECIPIENT_ALLOWLIST or API_AUTH_EMAIL"
            )
        allowlist = owner

    entries = {entry.strip().lower() for entry in allowlist.split(",") if entry.strip()}
    domain = address.rsplit("@", 1)[-1].lower()
    if address.lower() not in entries and domain not in entries:
        raise InvalidReportParameterError(
            "recipient_email is outside REPORT_RECIPIENT_ALLOWLIST"
        )
    return address


def _now() -> datetime:
    """Return current UTC datetime."""
    return datetime.now(timezone.utc)


async def _resolve_entity(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[Entity]:
    """Resolve the report's entity ONCE per run (F63-6).

    ``None`` for an unscoped report (no entity is named). Resolution is
    best-effort, exactly like the fiscal-year lookup: a store that cannot
    answer leaves the legacy presentation (uk-gaap / accrual) instead of
    failing the report. A real row always carries both values (the columns
    are NOT NULL with server defaults).
    """
    if entity_id is None:
        return None
    try:
        return await db.get(Entity, entity_id)
    except Exception:  # noqa: BLE001 — presentation must not break a report
        return None


async def _validate_explicit_entity(
    db: AsyncSession,
    entity_id: uuid.UUID,
) -> uuid.UUID:
    """An explicitly named company must exist AND be active (Kolega RPT-1)."""
    try:
        entity = await db.get(Entity, entity_id)
    except Exception as exc:  # noqa: BLE001 — fail closed
        raise ReportServiceError(
            "Entity scope could not be resolved; refusing an unscoped "
            "report",
            status_code=503,
        ) from exc
    if entity is None or not getattr(entity, "is_active", False):
        error = ReportServiceError(
            "entity not found or inactive", status_code=404
        )
        error.code = "entity_not_found"  # type: ignore[attr-defined]
        raise error
    return entity_id


async def _require_report_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The company a report request may read, or ``None`` for the legacy book.

    Kolega RPT-1: an ``entity_id`` in the request body was never checked
    against the caller's scope. It is now authoritative-but-validated:

    * explicit ``entity_id`` → must exist AND be active (404 ``entity_not_found``);
    * omitted → the single active entity (409 when several are active);
    * companies exist but none is active → 409 (an unattributed report would
      read no active company's book);
    * no company rows at all → ``None``, the legacy single-ledger scope;
    * a store that cannot answer → 503. "I could not check" is never
      "unscoped", which is what would pool every company's transactions.

    Returning the RESOLVED id (not the raw body value) is what closes the
    unscoped all-companies report for an ordinary single-entity deployment.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.services.entity_service import AmbiguousEntityError

    if entity_id is not None:
        return await _validate_explicit_entity(db, entity_id)

    try:
        from src.services.entity_service import get_active_entity

        active = await get_active_entity(db)
    except AmbiguousEntityError as exc:
        raise ReportServiceError(exc.message, status_code=409) from exc
    except Exception as exc:  # noqa: BLE001 — fail closed
        raise ReportServiceError(
            "Entity scope could not be resolved; refusing an unscoped report",
            status_code=503,
        ) from exc

    if active is not None:
        return active.id

    # "No active entity" and "no companies at all" are different facts. Only
    # the second is the legacy deployment; the first must not read an
    # unattributed book. A pre-F11 schema has no entities table and is the
    # legacy deployment too.
    try:
        rows = (await db.execute(select(Entity.id).limit(1))).scalars().all()
    except (ProgrammingError, OperationalError):
        return None
    except Exception as exc:  # noqa: BLE001 — fail closed
        raise ReportServiceError(
            "Entity scope could not be resolved; refusing an unscoped report",
            status_code=503,
        ) from exc
    if rows:
        raise ReportServiceError(
            "No active entity — every company is inactive; an explicit "
            "active entity_id is required",
            status_code=409,
        )
    return None


def _presentation_facts(entity: Optional[Entity]) -> tuple[str, str]:
    """Return ``(framework, basis)`` the report states, with legacy defaults."""
    framework = getattr(entity, "framework", None)
    if not isinstance(framework, str) or framework not in VALID_FRAMEWORKS:
        framework = "uk-gaap"
    basis = getattr(entity, "accounting_basis", None)
    if not isinstance(basis, str) or basis not in VALID_ACCOUNTING_BASES:
        basis = "accrual"
    return framework, basis


def _refuse_cash(
    entity: Optional[Entity], basis: str, report: str = "statement"
) -> None:
    """Raise the 409 when a statement this book cannot answer is asked for."""
    if basis != "cash":
        return
    name = getattr(entity, "name", None)
    raise CashBasisReportUnavailableError(
        name if isinstance(name, str) and name.strip() else "this entity",
        report,
    )


# Contract F41 — synthetic equity line carrying the pre-fiscal-year
# retained earnings (flow-derived; there is no real account behind it).
_RETAINED_EARNINGS_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-00000000f041")
_RETAINED_EARNINGS_ACCOUNT_CODE = "retained_earnings_brought_forward"
_CURRENT_PROFIT_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000f4")
_CURRENT_PROFIT_ACCOUNT_CODE = "profit_for_period"
_CURRENT_PROFIT_ACCOUNT_NAME = "Profit for the period"
_RETAINED_EARNINGS_ACCOUNT_NAME = "Retained earnings brought forward"


INVENTORY_UNMANAGED_CAVEAT_MESSAGE = (
    "Inventory is unmanaged for this company: COGS is not calculated, so "
    "gross profit and gross margin may be overstated."
)


def _attach_pl_caveats(
    report: ProfitAndLossReport,
    entity: Optional[Entity],
) -> ProfitAndLossReport:
    """Attach the D8 caveat when the resolved entity is inventory-unmanaged.

    Shared by the accrual and cash-basis return paths of :meth:`run_pl` so
    the canonical P&L (``POST /api/v1/reports/run`` and ``report.run``) always
    states the same qualification. Figures are never altered.
    """
    if entity is not None and getattr(entity, "inventory_unmanaged", False):
        report.caveats.append(
            ReportCaveat(
                code="inventory_unmanaged",
                message=INVENTORY_UNMANAGED_CAVEAT_MESSAGE,
            )
        )
    return report


def _assemble_pl(
    current: dict[uuid.UUID, tuple[Any, int]],
    previous: dict[uuid.UUID, tuple[Any, int]],
    *,
    data: ReportRunRequest,
    labels: dict[str, str],
    basis: str,
    framework: str,
    disclosure: Optional[CashBasisDisclosure] = None,
) -> ProfitAndLossReport:
    """Assemble the P&L from per-account signed totals (F64-1 extraction).

    ``current``/``previous`` map an account id to ``(account, credit − debit)``.
    Revenue lines read that sign directly; expense lines invert it (a debit is a
    positive expense). Both bases feed the same shape, so the accrual output is
    identical to the pre-F64-1 implementation.
    """

    def _line(aid: uuid.UUID, account: Any, amount: int, previous_amount: Optional[int]) -> PnLAccountLine:
        return PnLAccountLine(
            account_id=aid,
            account_code=account.code,
            account_name=account.name,
            amount=amount,
            previous_amount=previous_amount,
        )

    revenue_lines: list[PnLAccountLine] = []
    for aid, (account, signed) in sorted(current.items(), key=lambda kv: kv[1][0].code):
        if account.category != "Revenue":
            continue
        prev = previous.get(aid)
        revenue_lines.append(
            _line(aid, account, signed, prev[1] if prev is not None else None)
        )
    revenue_total = sum(line.amount for line in revenue_lines)
    prev_revenue_total = (
        sum(
            line.previous_amount
            for line in revenue_lines
            if line.previous_amount is not None
        )
        if data.comparison
        else None
    )
    revenue_section = PnLSection(
        section_name=labels["revenue"],
        accounts=revenue_lines,
        subtotal=revenue_total,
        previous_subtotal=prev_revenue_total,
    )

    direct_cost_lines: list[PnLAccountLine] = []
    expense_lines: list[PnLAccountLine] = []
    for aid, (account, signed) in sorted(current.items(), key=lambda kv: kv[1][0].code):
        if account.category != "Expense":
            continue
        prev = previous.get(aid)
        previous_amount = -prev[1] if prev is not None else None
        if account.type == "DirectCost":
            direct_cost_lines.append(
                _line(aid, account, -signed, previous_amount)
            )
        else:
            expense_lines.append(_line(aid, account, -signed, previous_amount))

    direct_costs_total = sum(line.amount for line in direct_cost_lines)
    prev_direct_costs_total = (
        sum(
            line.previous_amount
            for line in direct_cost_lines
            if line.previous_amount is not None
        )
        if data.comparison
        else None
    )
    direct_costs_section = PnLSection(
        section_name=labels["direct_costs"],
        accounts=direct_cost_lines,
        subtotal=direct_costs_total,
        previous_subtotal=prev_direct_costs_total,
    )

    expenses_total = sum(line.amount for line in expense_lines)
    prev_expenses_total = (
        sum(
            line.previous_amount
            for line in expense_lines
            if line.previous_amount is not None
        )
        if data.comparison
        else None
    )
    expenses_section = PnLSection(
        section_name=labels["expenses"],
        accounts=expense_lines,
        subtotal=expenses_total,
        previous_subtotal=prev_expenses_total,
    )

    gross_profit = revenue_total - direct_costs_total
    prev_gross_profit = (
        (prev_revenue_total - prev_direct_costs_total)
        if prev_revenue_total is not None and prev_direct_costs_total is not None
        else None
    )
    net_profit = gross_profit - expenses_total
    prev_net_profit = (
        (prev_gross_profit - prev_expenses_total)
        if prev_gross_profit is not None and prev_expenses_total is not None
        else None
    )

    return ProfitAndLossReport(
        report_type="profit_and_loss",
        start_date=data.start_date,
        end_date=data.end_date,
        comparison=data.comparison,
        revenue=revenue_section,
        direct_costs=direct_costs_section,
        gross_profit=gross_profit,
        gross_profit_label=labels["gross_profit"],
        previous_gross_profit=prev_gross_profit,
        expenses=expenses_section,
        net_profit=net_profit,
        net_profit_label=labels["net_profit"],
        previous_net_profit=prev_net_profit,
        basis=basis,
        cash_basis=disclosure,
        framework=framework,
        generated_at=_now(),
    )


# ---------------------------------------------------------------------------
# ReportService
# ---------------------------------------------------------------------------


class ReportService:
    """Stateless 5-stage report engine for core financial reports.

    STAGE 1: Validate parameters (period, format, comparison)
    STAGE 2: Query transactions/postings for the date range
    STAGE 3: Group by account category, compute totals, period comparison
    STAGE 4: Apply accounting rules (subtotals, P&L structure, BS equation)
    STAGE 5: Format output (JSON dict with sections)
    """

    # ------------------------------------------------------------------
    # Stage 1: Validate parameters
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_params(
        data: ReportRunRequest,
    ) -> None:
        """Validate report run parameters.

        Raises:
            InvalidReportParameterError if any parameter is invalid.
        """
        if data.start_date > data.end_date:
            raise InvalidReportParameterError(
                "start_date must be before or equal to end_date"
            )

        valid_templates = {
            "profit_and_loss",
            "balance_sheet",
            "trial_balance",
            "aged_ar",
            "aged_ap",
        }
        if data.template_name not in valid_templates:
            raise InvalidReportParameterError(
                f"Unknown template: {data.template_name}. "
                f"Must be one of: {', '.join(sorted(valid_templates))}"
            )

        valid_formats = {"json", "csv", "html", "pdf"}
        if data.format not in valid_formats:
            raise InvalidReportParameterError(
                f"Unknown format: {data.format}. Must be one of: {', '.join(sorted(valid_formats))}"
            )

    # ------------------------------------------------------------------
    # Stage 2: Query transactions/postings for the date range
    # ------------------------------------------------------------------

    @staticmethod
    async def _query_transactions(
        db: AsyncSession,
        start_date: date,
        end_date: date,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[Transaction]:
        """Fetch all posted transactions with postings, accounts, and VAT lines
        within the given date range.

        ``entity_id`` (Contract F20) scopes the query to one entity's rows.
        ``None`` means the LEGACY NULL book, not "no filter": an unscoped
        deployment's rows are the ones with no company, and a report must
        never sum every company's book into one statement.
        """
        stmt = (
            select(Transaction)
            .options(
                selectinload(Transaction.postings)
                .selectinload(Posting.account),
                selectinload(Transaction.postings)
                .selectinload(Posting.vat_lines),
            )
            .where(
                # Reversed originals stay in scope: their compensating entry
                # is posted, so the pair cancels. Dropping the original
                # restates the period (review finding 3).
                Transaction.status.in_(("posted", "reversed")),
                func.coalesce(
                    Transaction.effective_date, func.date(Transaction.recorded_at)
                ) >= start_date,
                func.coalesce(
                    Transaction.effective_date, func.date(Transaction.recorded_at)
                ) <= end_date,
            )
            .order_by(Transaction.effective_date)
        )
        if entity_id is None:
            stmt = stmt.where(Transaction.entity_id.is_(None))
        else:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def _query_transactions_for_balance(
        db: AsyncSession,
        as_of_date: date,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[Transaction]:
        """Fetch all posted transactions up to the given date for balance sheet.

        ``entity_id`` (Contract F20) scopes the query to one entity's rows.
        ``None`` means the LEGACY NULL book, never "every company" — a
        balance sheet must not pool two companies' postings.
        """
        stmt = (
            select(Transaction)
            .options(
                selectinload(Transaction.postings)
                .selectinload(Posting.account),
            )
            .where(
                Transaction.status.in_(("posted", "reversed")),
                func.coalesce(
                    Transaction.effective_date, func.date(Transaction.recorded_at)
                ) <= as_of_date,
            )
        )
        if entity_id is None:
            stmt = stmt.where(Transaction.entity_id.is_(None))
        else:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Stage 3 & 4: Group by category + apply accounting rules
    # ------------------------------------------------------------------

    @staticmethod
    def _group_postings_by_account(
        transactions: list[Transaction],
    ) -> dict[uuid.UUID, dict[str, Any]]:
        """Group postings by account_id, returning debit/credit sums."""
        accounts: dict[uuid.UUID, dict[str, Any]] = {}
        for txn in transactions:
            for posting in txn.postings:
                if posting.account is None:
                    continue
                aid = posting.account_id
                if aid not in accounts:
                    accounts[aid] = {
                        "account": posting.account,
                        "debit_total": 0,
                        "credit_total": 0,
                    }
                accounts[aid]["debit_total"] += posting.debit_amount
                accounts[aid]["credit_total"] += posting.credit_amount
        return accounts

    # ------------------------------------------------------------------
    # Contract F41 — prior-period P&L net (retained earnings brought forward)
    # ------------------------------------------------------------------

    @staticmethod
    def _pl_net_between(
        transactions: list[Transaction],
        start: Optional[date],
        end: Optional[date] = None,
    ) -> int:
        """Revenue - direct costs - expenses for transactions in a window."""
        revenue = 0
        direct_costs = 0
        expenses = 0
        for txn in transactions:
            txn_date = txn.effective_date
            if txn_date is None:
                continue
            if start is not None and txn_date < start:
                continue
            if end is not None and txn_date > end:
                continue
            for posting in txn.postings:
                if posting.account is None:
                    continue
                category = posting.account.category
                if category == "Revenue":
                    revenue += posting.credit_amount - posting.debit_amount
                elif category == "Expense":
                    if posting.account.type == "DirectCost":
                        direct_costs += (
                            posting.debit_amount - posting.credit_amount
                        )
                    else:
                        expenses += posting.debit_amount - posting.credit_amount
        return revenue - direct_costs - expenses

    @staticmethod
    async def _fiscal_window_start(
        db: AsyncSession,
        as_of_date: date,
        entity_id: Optional[uuid.UUID],
        entity: Optional[Entity] = None,
    ) -> date:
        """Most recent occurrence of the entity's fiscal-year start (UK fallback).

        ``entity`` is the already-resolved row when the caller resolved it once
        (F63-6); otherwise the row is fetched here, best-effort.
        """
        fiscal_year_start = "04-06"
        resolved = entity
        if resolved is None:
            try:
                resolved = (
                    await db.get(Entity, entity_id) if entity_id is not None else None
                )
            except Exception:  # noqa: BLE001 — resolution is best-effort
                resolved = None
        if (
            resolved is not None
            and isinstance(resolved.fiscal_year_start, str)
            and resolved.fiscal_year_start
        ):
            fiscal_year_start = resolved.fiscal_year_start
        try:
            month, day = (int(part) for part in fiscal_year_start.split("-"))
            window_start = date(as_of_date.year, month, day)
            if window_start > as_of_date:
                window_start = date(as_of_date.year - 1, month, day)
        except (TypeError, ValueError, AttributeError):
            window_start = date(as_of_date.year, 4, 6)
            if window_start > as_of_date:
                window_start = date(as_of_date.year - 1, 4, 6)
        return window_start

    @staticmethod
    async def _prior_period_pl_net(
        db: AsyncSession,
        as_of_date: date,
        entity_id: Optional[uuid.UUID],
        transactions: list[Transaction],
        entity: Optional[Entity] = None,
    ) -> int:
        """P&L net of postings STRICTLY BEFORE the current fiscal window (F41).

        ``entity_id=None`` is an UNSCOPED report, not "no equity": it uses the
        default fiscal window (UK 6 April) over every transaction in the list.
        Returning 0 here left the balance sheet short by the accumulated P&L.

        ``entity`` is the row the caller already resolved (F63-6): one
        resolution per run, not one per helper.
        """
        window_start = await ReportService._fiscal_window_start(
            db, as_of_date, entity_id, entity=entity
        )
        prior_end = window_start - timedelta(days=1)
        return ReportService._pl_net_between(transactions, None, prior_end)

    @staticmethod
    async def _current_period_pl_net(
        db: AsyncSession,
        as_of_date: date,
        entity_id: Optional[uuid.UUID],
        transactions: list[Transaction],
        entity: Optional[Entity] = None,
    ) -> int:
        """P&L net of the current fiscal window (review finding 4).

        Without this line the balance sheet's assets include the period's
        profit but equity does not, so it can never balance — whether or not
        an entity is scoped. ``entity`` is the caller's single resolution
        (F63-6).
        """
        window_start = await ReportService._fiscal_window_start(
            db, as_of_date, entity_id, entity=entity
        )
        return ReportService._pl_net_between(
            transactions, window_start, as_of_date
        )

    # ------------------------------------------------------------------
    # run_pl — Profit & Loss
    # ------------------------------------------------------------------

    @staticmethod
    def _pl_totals(
        transactions: list[Transaction],
    ) -> dict[uuid.UUID, tuple[Any, int]]:
        """Revenue/expense accounts and their signed (credit-positive) totals.

        One shape for both bases: the accrual path builds this from postings,
        the cash path from recognitions (F64-1), and ``_assemble_pl`` renders
        either.
        """
        totals: dict[uuid.UUID, tuple[Any, int]] = {}
        for txn in transactions:
            for posting in txn.postings:
                account = posting.account
                if account is None or account.category not in ("Revenue", "Expense"):
                    continue
                amount = posting.credit_amount - posting.debit_amount
                existing = totals.get(account.id)
                if existing is None:
                    totals[account.id] = (account, amount)
                else:
                    totals[account.id] = (existing[0], existing[1] + amount)
        return totals

    @staticmethod
    async def run_pl(
        db: AsyncSession,
        data: ReportRunRequest,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ProfitAndLossReport:
        """Generate a Profit & Loss (Income Statement) report.

        Structure:
          Revenue - Direct Costs = Gross Profit
          Gross Profit - Expenses = Net Profit

        ``entity_id`` (Contract F20) scopes the underlying queries to one
        entity's rows; ``None`` = legacy unfiltered.

        F63-6: the entity is resolved ONCE here. Its ``framework`` chooses the
        words (Turnover vs Revenue vs …) and its ``accounting_basis`` decides
        how revenue and expense are timed.

        F64-1: a ``cash`` entity is no longer refused — its P&L is the
        settlement view computed by :class:`CashBasisService`, which carries an
        auditable accrual-to-cash bridge in ``cash_basis``. An ``accrual``
        entity's report is unchanged, byte for byte.

        D8 caveat: when the resolved entity is ``inventory_unmanaged``, the
        report carries an ``inventory_unmanaged`` caveat on BOTH the accrual
        and cash-basis paths. This canonical P&L (``report.run`` / MCP and
        ``POST /api/v1/reports/run``) carries it; the legacy Formance report
        engine is out of scope.
        """
        # Stage 1: validate
        ReportService._validate_params(data)

        entity = await _resolve_entity(db, entity_id)
        framework, basis = _presentation_facts(entity)
        labels = labels_for(framework)

        if basis == "cash" and entity is not None:
            from src.services.cash_basis import (
                CashBasisService,
                ControlAccountMismatchError,
            )

            try:
                report = await CashBasisService.build_pl(
                    db, data, entity, framework, labels
                )
                return _attach_pl_caveats(report, entity)
            except ControlAccountMismatchError as exc:
                error = ReportServiceError(exc.message, status_code=exc.status_code)
                error.code = exc.code  # type: ignore[attr-defined]
                raise error from exc

        # Stage 2: query (accrual, the legacy path)
        transactions = await ReportService._query_transactions(
            db, data.start_date, data.end_date, entity_id=entity_id
        )

        # Previous period for comparison
        previous: dict[uuid.UUID, tuple[Any, int]] = {}
        if data.comparison:
            delta = data.end_date - data.start_date
            prev_start = data.start_date - delta - timedelta(days=1)
            prev_end = data.start_date - timedelta(days=1)
            previous = ReportService._pl_totals(
                await ReportService._query_transactions(
                    db, prev_start, prev_end, entity_id=entity_id
                )
            )

        # Stages 3-5: group, apply the P&L rules, format
        return _attach_pl_caveats(
            _assemble_pl(
                ReportService._pl_totals(transactions),
                previous,
                data=data,
                labels=labels,
                basis=basis,
                framework=framework,
            ),
            entity,
        )

    # ------------------------------------------------------------------
    # run_bs — Balance Sheet
    # ------------------------------------------------------------------

    @staticmethod
    async def run_bs(
        db: AsyncSession,
        data: ReportRunRequest,
        entity_id: Optional[uuid.UUID] = None,
    ) -> BalanceSheetReport:
        """Generate a Balance Sheet (Statement of Financial Position).

        Structure:
          Current Assets + Fixed Assets = Total Assets
          Current Liabilities + Long-term Liabilities + Equity = Total L+E
          Must balance: Total Assets == Total Liabilities + Equity

        ``entity_id`` (Contract F20) scopes the underlying queries to one
        entity's rows; ``None`` = legacy unfiltered.

        F63-6: one entity resolution per run — its ``framework`` names the
        equity section, its ``accounting_basis`` decides whether the statement
        can exist (a cash entity is a 409, not an invented figure).
        """
        # Stage 1: validate
        ReportService._validate_params(data)

        entity = await _resolve_entity(db, entity_id)
        framework, basis = _presentation_facts(entity)
        _refuse_cash(entity, basis, "balance sheet")
        labels = labels_for(framework)

        # Use end_date as the as_of_date for balance sheet
        as_of_date = data.end_date

        # Stage 2: query all transactions up to as_of_date
        transactions = await ReportService._query_transactions_for_balance(
            db, as_of_date, entity_id=entity_id
        )

        # Stage 3: group by account
        accounts = ReportService._group_postings_by_account(transactions)

        # For balance sheet:
        # Assets: normal debit balance (debit - credit)
        # Liabilities: normal credit balance (credit - debit)
        # Equity: normal credit balance (credit - debit)

        def _net_balance(info: dict[str, Any], is_asset: bool) -> int:
            """Compute balance based on normal balance side."""
            if is_asset:
                return info["debit_total"] - info["credit_total"]
            else:
                return info["credit_total"] - info["debit_total"]

        # Current Assets: Asset category with type Bank or CurrentAsset
        ca_accounts = {
            aid: info for aid, info in accounts.items()
            if info["account"].category == "Asset"
            and info["account"].type in ("Bank", "CurrentAsset")
        }
        ca_lines: list[BSAccountLine] = []
        for aid, info in sorted(ca_accounts.items(), key=lambda x: x[1]["account"].code):
            ca_lines.append(BSAccountLine(
                account_id=aid,
                account_code=info["account"].code,
                account_name=info["account"].name,
                amount=_net_balance(info, is_asset=True),
            ))
        ca_total = sum(l.amount for l in ca_lines)

        current_assets = BSSection(
            section_name="Current Assets",
            accounts=ca_lines,
            subtotal=ca_total,
        )

        # Fixed Assets: Asset category with type FixedAsset
        fa_accounts = {
            aid: info for aid, info in accounts.items()
            if info["account"].category == "Asset"
            and info["account"].type == "FixedAsset"
        }
        fa_lines: list[BSAccountLine] = []
        for aid, info in sorted(fa_accounts.items(), key=lambda x: x[1]["account"].code):
            fa_lines.append(BSAccountLine(
                account_id=aid,
                account_code=info["account"].code,
                account_name=info["account"].name,
                amount=_net_balance(info, is_asset=True),
            ))
        fa_total = sum(l.amount for l in fa_lines)

        fixed_assets = BSSection(
            section_name="Fixed Assets",
            accounts=fa_lines,
            subtotal=fa_total,
        )

        # Stage 4: Total Assets
        total_assets = ca_total + fa_total

        # Current Liabilities
        cl_accounts = {
            aid: info for aid, info in accounts.items()
            if info["account"].category == "Liability"
            and info["account"].type == "CurrentLiability"
        }
        cl_lines: list[BSAccountLine] = []
        for aid, info in sorted(cl_accounts.items(), key=lambda x: x[1]["account"].code):
            cl_lines.append(BSAccountLine(
                account_id=aid,
                account_code=info["account"].code,
                account_name=info["account"].name,
                amount=_net_balance(info, is_asset=False),
            ))
        cl_total = sum(l.amount for l in cl_lines)

        current_liabilities = BSSection(
            section_name="Current Liabilities",
            accounts=cl_lines,
            subtotal=cl_total,
        )

        # Long-term Liabilities
        ll_accounts = {
            aid: info for aid, info in accounts.items()
            if info["account"].category == "Liability"
            and info["account"].type == "LongTermLiability"
        }
        ll_lines: list[BSAccountLine] = []
        for aid, info in sorted(ll_accounts.items(), key=lambda x: x[1]["account"].code):
            ll_lines.append(BSAccountLine(
                account_id=aid,
                account_code=info["account"].code,
                account_name=info["account"].name,
                amount=_net_balance(info, is_asset=False),
            ))
        ll_total = sum(l.amount for l in ll_lines)

        long_term_liabilities = BSSection(
            section_name="Long-term Liabilities",
            accounts=ll_lines,
            subtotal=ll_total,
        )

        total_liabilities = cl_total + ll_total

        # Equity
        eq_accounts = {
            aid: info for aid, info in accounts.items()
            if info["account"].category == "Equity"
        }
        eq_lines: list[BSAccountLine] = []
        for aid, info in sorted(eq_accounts.items(), key=lambda x: x[1]["account"].code):
            eq_lines.append(BSAccountLine(
                account_id=aid,
                account_code=info["account"].code,
                account_name=info["account"].name,
                amount=_net_balance(info, is_asset=False),
            ))
        eq_total = sum(l.amount for l in eq_lines)

        # Contract F41: the pre-fiscal-window P&L net becomes a synthetic
        # retained-earnings equity line so the Postgres equity matches the
        # engine's ``retained_earnings_brought_forward``, and the current
        # period's profit is a second synthetic line.
        #
        # These are added for EVERY scope, including entity_id=None. The
        # previous version skipped them when no entity was named, which left
        # an unscoped balance sheet short by exactly the accumulated P&L — a
        # sheet that cannot balance, which is what the scheduler mailed
        # (2026-11-28: assets 18,527.50 against liabilities+equity 12,687.50,
        # while the trial balance for the same date balanced to the penny).
        retained_pence = await ReportService._prior_period_pl_net(
            db, as_of_date, entity_id, transactions, entity=entity
        )
        eq_lines.append(BSAccountLine(
            account_id=_RETAINED_EARNINGS_ACCOUNT_ID,
            account_code=_RETAINED_EARNINGS_ACCOUNT_CODE,
            account_name=_RETAINED_EARNINGS_ACCOUNT_NAME,
            amount=retained_pence,
        ))
        eq_total += retained_pence

        current_profit_pence = await ReportService._current_period_pl_net(
            db, as_of_date, entity_id, transactions, entity=entity
        )
        eq_lines.append(BSAccountLine(
            account_id=_CURRENT_PROFIT_ACCOUNT_ID,
            account_code=_CURRENT_PROFIT_ACCOUNT_CODE,
            account_name=_CURRENT_PROFIT_ACCOUNT_NAME,
            amount=current_profit_pence,
        ))
        eq_total += current_profit_pence

        equity = BSSection(
            section_name=labels["equity"],
            accounts=eq_lines,
            subtotal=eq_total,
        )

        total_liabilities_and_equity = total_liabilities + eq_total
        balanced = total_assets == total_liabilities_and_equity

        # Stage 5: format output
        return BalanceSheetReport(
            report_type="balance_sheet",
            as_of_date=as_of_date,
            current_assets=current_assets,
            fixed_assets=fixed_assets,
            total_assets=total_assets,
            current_liabilities=current_liabilities,
            long_term_liabilities=long_term_liabilities,
            total_liabilities=total_liabilities,
            equity=equity,
            total_equity=eq_total,
            total_liabilities_and_equity=total_liabilities_and_equity,
            balanced=balanced,
            basis=basis,
            framework=framework,
            generated_at=_now(),
        )

    # ------------------------------------------------------------------
    # run_tb — Trial Balance
    # ------------------------------------------------------------------

    @staticmethod
    async def run_tb(
        db: AsyncSession,
        data: ReportRunRequest,
        entity_id: Optional[uuid.UUID] = None,
    ) -> TrialBalanceReport:
        """Generate a Trial Balance report.

        Lists every account with debit/credit totals and verifies
        total debits == total credits.

        ``entity_id`` (Contract F20) scopes the underlying queries to one
        entity's rows; ``None`` = legacy unfiltered.

        F63-6: a trial balance lists balances, so it is basis-independent and
        stays available for a CASH entity too — it only carries the labels so
        the reader knows which book they are looking at.
        """
        # Stage 1: validate
        ReportService._validate_params(data)

        entity = await _resolve_entity(db, entity_id)
        framework, basis = _presentation_facts(entity)

        # Stage 2: query
        transactions = await ReportService._query_transactions(
            db, data.start_date, data.end_date, entity_id=entity_id
        )

        # Stage 3: group by account
        accounts = ReportService._group_postings_by_account(transactions)

        # Stage 3 continued: build lines
        tb_lines: list[TrialBalanceLine] = []
        total_debits = 0
        total_credits = 0

        for aid, info in sorted(accounts.items(), key=lambda x: x[1]["account"].code):
            dr = info["debit_total"]
            cr = info["credit_total"]
            net = dr - cr
            total_debits += dr
            total_credits += cr
            tb_lines.append(TrialBalanceLine(
                account_id=aid,
                account_code=info["account"].code,
                account_name=info["account"].name,
                category=info["account"].category,
                debit_amount=dr,
                credit_amount=cr,
                net_amount=net,
            ))

        # Stage 4: verify balance
        difference = total_debits - total_credits
        balanced = difference == 0

        # Stage 5: format output
        return TrialBalanceReport(
            report_type="trial_balance",
            start_date=data.start_date,
            end_date=data.end_date,
            accounts=tb_lines,
            total_debits=total_debits,
            total_credits=total_credits,
            difference=difference,
            balanced=balanced,
            basis=basis,
            framework=framework,
            generated_at=_now(),
        )

    # ------------------------------------------------------------------
    # run_ar_aging — Aged Accounts Receivable
    # ------------------------------------------------------------------

    @staticmethod
    async def run_ar_aging(
        db: AsyncSession,
        data: ReportRunRequest,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AgedARReport:
        """Generate an Aged Accounts Receivable report from unpaid invoices
        and the entity's open cutover opening items.

        Buckets: 0-30, 31-60, 61-90, 90+ days past due.

        F63-6: an AR aging is an accrual view (unpaid invoices), so a cash
        entity is refused with 409 — the same refusal as P&L and the balance
        sheet, and for the same reason.

        F-MA-02: when the report is entity-scoped, each open ``ar_invoice`` /
        ``ar_credit`` opening item is a line of its own. It ages from the
        item's due date and an ``ar_credit`` is negative outstanding — the
        invoice lines are untouched. An unscoped report keeps its historical
        behaviour (there is no entity whose items it could read).
        """
        # Stage 1: validate
        ReportService._validate_params(data)

        entity = await _resolve_entity(db, entity_id)
        framework, basis = _presentation_facts(entity)
        _refuse_cash(entity, basis, "aging report")

        as_of_date = data.end_date

        # Invoices carry an entity column (F57), so the report's resolved
        # scope is the isolation mechanism (round-5 finding 1ab2ddb9). A
        # multi-entity deployment is still refused as an extra guard: a
        # single report over several active companies is ambiguous, and the
        # Formance aged-receivables report is the multi-entity surface.
        active_entities = list(
            (
                await db.execute(select(Entity.id).where(Entity.is_active.is_(True)))
            ).scalars().all()
        )
        if len([e for e in active_entities if e is not None]) > 1:
            raise ReportServiceError(
                "aged_ar cannot run while several companies are active: "
                "use the Formance aged-receivables report in multi-entity mode"
            )

        # Stage 2: query unpaid invoices of THIS book. ``None`` is the legacy
        # NULL book, never "every company": a scoped report must not age
        # another company's debtors, and an unscoped one must not age a
        # company's. The invoice's contact and credit notes are reached
        # through the scoped rows, so they need no predicate of their own.
        stmt = (
            select(Invoice)
            .options(selectinload(Invoice.contact))
            .where(
                Invoice.status.notin_(["paid", "cancelled", "draft"]),
                Invoice.due_date <= as_of_date,
                (
                    Invoice.entity_id.is_(None)
                    if entity_id is None
                    else Invoice.entity_id == entity_id
                ),
            )
            .order_by(Invoice.due_date)
        )
        result = await db.execute(stmt)
        invoices = list(result.scalars().all())

        # Stage 3: group by age bucket
        lines: list[AgedARLine] = []
        buckets_data: dict[str, dict[str, Any]] = {
            "0-30": {"count": 0, "total": 0},
            "31-60": {"count": 0, "total": 0},
            "61-90": {"count": 0, "total": 0},
            "90+": {"count": 0, "total": 0},
        }
        total_outstanding = 0

        for inv in invoices:
            days_overdue = (as_of_date - inv.due_date).days
            if days_overdue <= 30:
                bucket = "0-30"
            elif days_overdue <= 60:
                bucket = "31-60"
            elif days_overdue <= 90:
                bucket = "61-90"
            else:
                bucket = "90+"

            outstanding = inv.total
            # Subtract credit notes
            for cn in inv.credit_notes:
                outstanding += cn.total  # Credit note totals are negative

            if outstanding <= 0:
                continue

            contact_name = inv.contact.name if inv.contact else "Unknown"
            lines.append(AgedARLine(
                invoice_id=inv.id,
                invoice_reference=inv.reference,
                contact_name=contact_name,
                due_date=inv.due_date,
                days_overdue=days_overdue,
                bucket=bucket,
                outstanding=outstanding,
                source="invoice",
            ))
            buckets_data[bucket]["count"] += 1
            buckets_data[bucket]["total"] += outstanding
            total_outstanding += outstanding

        # Opening items (Contract F-MA-02): one line per open AR item. The
        # item carries its own contact and due date; an ar_credit is a
        # negative line, never a payment. Scoped to the report's entity — an
        # unscoped legacy report has no entity whose items it could read.
        if entity_id is not None:
            opening_stmt = (
                select(OpeningItem, Contact.name)
                .outerjoin(Contact, Contact.id == OpeningItem.contact_id)
                .where(
                    OpeningItem.entity_id == entity_id,
                    OpeningItem.status == "open",
                    OpeningItem.kind.in_(("ar_invoice", "ar_credit")),
                )
                .order_by(OpeningItem.due_date, OpeningItem.id)
            )
            opening_rows = (await db.execute(opening_stmt)).all()
            for item, item_contact_name in opening_rows:
                # AR items require a due date at posting; fall back to the
                # issue date only for a row that predates that rule.
                due_date = item.due_date or item.issue_date
                days_overdue = (as_of_date - due_date).days
                if days_overdue <= 30:
                    bucket = "0-30"
                elif days_overdue <= 60:
                    bucket = "31-60"
                elif days_overdue <= 90:
                    bucket = "61-90"
                else:
                    bucket = "90+"

                outstanding = (
                    item.outstanding_minor
                    if item.kind == "ar_invoice"
                    else -item.outstanding_minor
                )
                lines.append(AgedARLine(
                    invoice_id=None,
                    invoice_reference=item.document_reference,
                    contact_name=item_contact_name or "Unknown",
                    due_date=due_date,
                    days_overdue=days_overdue,
                    bucket=bucket,
                    outstanding=outstanding,
                    source="opening_item",
                    opening_item_id=item.id,
                ))
                buckets_data[bucket]["count"] += 1
                buckets_data[bucket]["total"] += outstanding
                total_outstanding += outstanding

        # Stage 4: buckets summary
        buckets = [
            AgingBucket(bucket=k, count=v["count"], total=v["total"])
            for k, v in buckets_data.items()
        ]

        # Stage 5: format output
        return AgedARReport(
            report_type="aged_ar",
            as_of_date=as_of_date,
            lines=lines,
            buckets=buckets,
            total_outstanding=total_outstanding,
            basis=basis,
            framework=framework,
            generated_at=_now(),
        )

    # ------------------------------------------------------------------
    # run_ap_aging — Aged Accounts Payable
    # ------------------------------------------------------------------

    @staticmethod
    async def run_ap_aging(
        db: AsyncSession,
        data: ReportRunRequest,
        entity_id: Optional[uuid.UUID] = None,
    ) -> AgedAPReport:
        """Aged accounts payable derived from the Trade Creditors account
        plus the entity's open cutover opening items.

        Every credit movement on 2000 is a bill; every debit movement is a
        payment/offset. Payments are applied FIFO to the oldest bills. This
        replaces the old "sum every expense posting forever" logic, which
        never reduced on payment and counted other entities (review
        findings 2/2b and the AP overstatement finding).

        F-MA-02: journals stamped with a cutover batch are excluded from the
        legacy query — their opening items are the only representation of
        that balance, so nothing is counted twice. Each open ``ap_bill`` /
        ``ap_credit`` item is then a line of its own, aging from its due
        date; an ``ap_credit`` is negative and never enters the FIFO payments
        pool. Both additions need the report's entity, so an unscoped report
        keeps its historical behaviour.
        """
        # Stage 1: validate
        ReportService._validate_params(data)

        entity = await _resolve_entity(db, entity_id)
        framework, basis = _presentation_facts(entity)
        _refuse_cash(entity, basis, "aging report")

        as_of_date = data.end_date

        # Stage 2: open items on the Trade Creditors control account
        stmt = (
            select(Transaction)
            .options(
                selectinload(Transaction.postings)
                .selectinload(Posting.account),
            )
            .where(
                Transaction.status.in_(("posted", "reversed")),
                # F-MA-02: a cutover journal's AP is carried by its opening
                # item. Counting the stamped journal here as well would show
                # the same balance twice.
                Transaction.migration_batch_id.is_(None),
                func.coalesce(
                    Transaction.effective_date, func.date(Transaction.recorded_at)
                ) <= as_of_date,
            )
            .order_by(Transaction.effective_date)
        )
        if entity_id is None:
            # The legacy NULL book only: an unscoped report must not age
            # every company's payables in one list.
            stmt = stmt.where(Transaction.entity_id.is_(None))
        else:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        result = await db.execute(stmt)
        transactions = list(result.scalars().all())

        # Legacy bills name a contact but Transaction has no relationship for
        # it; load every name in one query instead of one per bill.
        contact_ids = {
            txn.contact_id for txn in transactions if txn.contact_id is not None
        }
        contact_names: dict[uuid.UUID, str] = {}
        if contact_ids:
            contact_rows = (
                await db.execute(
                    select(Contact.id, Contact.name).where(
                        Contact.id.in_(contact_ids)
                    )
                )
            ).all()
            contact_names = {row[0]: row[1] for row in contact_rows}

        # Stage 3: bills (credits on 2000) and payments (debits on 2000)
        bills: list[list] = []  # [effective_date, txn, outstanding]
        payments_total = 0
        for txn in transactions:
            credit = 0
            debit = 0
            for posting in txn.postings:
                if posting.account is not None and posting.account.code == "2000":
                    credit += posting.credit_amount
                    debit += posting.debit_amount
            net = credit - debit
            if net > 0:
                effective_date = txn.effective_date or txn.recorded_at.date()
                bills.append([effective_date, txn, net])
            elif net < 0:
                payments_total += -net

        # FIFO: payments settle the oldest bills first
        remaining_payments = payments_total
        for bill in bills:
            if remaining_payments <= 0:
                break
            applied = min(remaining_payments, bill[2])
            bill[2] -= applied
            remaining_payments -= applied

        lines: list[AgedAPLine] = []
        buckets_data: dict[str, dict[str, Any]] = {
            "0-30": {"count": 0, "total": 0},
            "31-60": {"count": 0, "total": 0},
            "61-90": {"count": 0, "total": 0},
            "90+": {"count": 0, "total": 0},
        }
        total_outstanding = 0

        for effective_date, txn, outstanding in bills:
            if outstanding <= 0:
                continue
            days_overdue = (as_of_date - effective_date).days
            if days_overdue <= 30:
                bucket = "0-30"
            elif days_overdue <= 60:
                bucket = "31-60"
            elif days_overdue <= 90:
                bucket = "61-90"
            else:
                bucket = "90+"

            lines.append(AgedAPLine(
                transaction_id=txn.id,
                transaction_reference=txn.reference,
                account_name="Trade Creditors",
                effective_date=effective_date,
                days_overdue=days_overdue,
                bucket=bucket,
                outstanding=outstanding,
                source="transaction",
                contact_name=contact_names.get(txn.contact_id),
                due_date=effective_date,
            ))
            buckets_data[bucket]["count"] += 1
            buckets_data[bucket]["total"] += outstanding
            total_outstanding += outstanding

        # Opening items (Contract F-MA-02): the open AP sub-ledger carried
        # across a Mode A cutover. The legacy query above excluded every
        # batch-stamped journal, so these lines are the only representation
        # of the cutover's 2000 credits. An ap_credit is a negative line and
        # never joins the FIFO payments pool.
        if entity_id is not None:
            opening_stmt = (
                select(OpeningItem, Contact.name, Transaction.reference)
                .outerjoin(Contact, Contact.id == OpeningItem.contact_id)
                .outerjoin(
                    Transaction, Transaction.id == OpeningItem.transaction_id
                )
                .where(
                    OpeningItem.entity_id == entity_id,
                    OpeningItem.status == "open",
                    OpeningItem.kind.in_(("ap_bill", "ap_credit")),
                )
                .order_by(OpeningItem.due_date, OpeningItem.id)
            )
            opening_rows = (await db.execute(opening_stmt)).all()
            for item, item_contact_name, linked_reference in opening_rows:
                effective_date = item.issue_date
                due_date = item.due_date or effective_date
                days_overdue = (as_of_date - due_date).days
                if days_overdue <= 30:
                    bucket = "0-30"
                elif days_overdue <= 60:
                    bucket = "31-60"
                elif days_overdue <= 90:
                    bucket = "61-90"
                else:
                    bucket = "90+"

                outstanding = (
                    item.outstanding_minor
                    if item.kind == "ap_bill"
                    else -item.outstanding_minor
                )
                lines.append(AgedAPLine(
                    transaction_id=item.transaction_id,
                    transaction_reference=(
                        linked_reference
                        or f"MIG-{item.kind}-{item.external_id}"
                    ),
                    account_name="Trade Creditors",
                    effective_date=effective_date,
                    days_overdue=days_overdue,
                    bucket=bucket,
                    outstanding=outstanding,
                    source="opening_item",
                    opening_item_id=item.id,
                    contact_name=item_contact_name,
                    due_date=due_date,
                ))
                buckets_data[bucket]["count"] += 1
                buckets_data[bucket]["total"] += outstanding
                total_outstanding += outstanding

        # Stage 4: buckets summary
        buckets = [
            AgingBucket(bucket=k, count=v["count"], total=v["total"])
            for k, v in buckets_data.items()
        ]

        # Stage 5: format output
        return AgedAPReport(
            report_type="aged_ap",
            as_of_date=as_of_date,
            lines=lines,
            buckets=buckets,
            total_outstanding=total_outstanding,
            basis=basis,
            framework=framework,
            generated_at=_now(),
        )

    # ------------------------------------------------------------------
    # run — main entry point, dispatches to specific report type
    # ------------------------------------------------------------------

    @staticmethod
    async def run(
        db: AsyncSession,
        data: ReportRunRequest,
        *,
        require_entity_scope: bool = False,
    ) -> ReportRunResponse:
        """Run any report by template_name.

        Dispatches to the appropriate sub-method based on template_name.

        ``require_entity_scope`` (Kolega RPT-1) is the HTTP door's contract:
        an omitted ``entity_id`` must resolve the single active company and
        refuse ambiguity (409) or an unreadable store (503). Without it — the
        scheduler path — an explicit id is still validated, but an omitted
        one keeps the legacy unscoped behaviour (F63-6 H3).
        """
        # Stage 1: validate
        ReportService._validate_params(data)

        # Kolega RPT-1 — the body's entity_id is a claim, not a scope: validate
        # it here, and dispatch with the resolved value.
        #
        # ``require_entity_scope`` is what the HTTP route passes: an omitted
        # id must resolve the single active company (and refuse ambiguity /
        # an unreadable store) instead of pooling every company's book. The
        # scheduler resolves the entity itself and deliberately KEEPS the
        # legacy unscoped run when none or several are active (F63-6 H3), so
        # it calls with the default and only the explicit id is validated.
        if require_entity_scope:
            scope = await _require_report_scope(db, data.entity_id)
        elif data.entity_id is not None:
            scope = await _validate_explicit_entity(db, data.entity_id)
        else:
            scope = None
        if scope != data.entity_id:
            data = data.model_copy(update={"entity_id": scope})

        template_name = data.template_name

        if template_name == "profit_and_loss":
            report = await ReportService.run_pl(db, data, entity_id=data.entity_id)
        elif template_name == "balance_sheet":
            report = await ReportService.run_bs(db, data, entity_id=data.entity_id)
        elif template_name == "trial_balance":
            report = await ReportService.run_tb(db, data, entity_id=data.entity_id)
        elif template_name == "aged_ar":
            report = await ReportService.run_ar_aging(db, data, entity_id=data.entity_id)
        elif template_name == "aged_ap":
            report = await ReportService.run_ap_aging(db, data, entity_id=data.entity_id)
        else:
            raise ReportTemplateNotFoundError(template_name)

        return ReportRunResponse(
            report_type=template_name,
            report=report.model_dump(),
            format=data.format,
        )

    # ------------------------------------------------------------------
    # Templates management
    # ------------------------------------------------------------------

    @staticmethod
    async def list_templates(
        db: AsyncSession,
        *,
        category: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ReportTemplateResponse], int]:
        """List report templates with optional category filter."""
        stmt = select(ReportTemplate)

        if category:
            stmt = stmt.where(ReportTemplate.category == category)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(ReportTemplate.name).offset(offset).limit(limit)
        result = await db.execute(stmt)
        templates = list(result.scalars().all())

        return [_template_to_response(t) for t in templates], total

    @staticmethod
    async def get_template(
        db: AsyncSession,
        template_id: uuid.UUID,
    ) -> Optional[ReportTemplateResponse]:
        """Get a single report template by ID."""
        tmpl = await db.get(ReportTemplate, template_id)
        if tmpl is None:
            return None
        return _template_to_response(tmpl)

    # ------------------------------------------------------------------
    # Scheduled reports management
    # ------------------------------------------------------------------

    @staticmethod
    async def resolve_scope(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
    ) -> Optional[uuid.UUID]:
        """Resolve and validate the company a schedule may read (RPT-1)."""
        return await _require_report_scope(db, entity_id)

    @staticmethod
    async def create_schedule(
        db: AsyncSession,
        data: ScheduleReportCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ScheduledReportResponse:
        """Create a new scheduled report for one company's book.

        ``entity_id`` is the route's resolved scope (Kolega SEC-R4): the
        schedule persists it, so every later list/get/delete/run is bounded
        to that company instead of the whole deployment.
        """
        # M23 — the address a standing delivery mails to is validated before
        # anything is stored, so a bad or disallowed recipient never becomes
        # a scheduled send.
        recipient_email = validate_report_recipient(data.recipient_email)

        # Verify template exists
        tmpl = await db.get(ReportTemplate, data.template_id)
        if tmpl is None:
            raise InvalidReportParameterError(
                f"Template with id '{data.template_id}' not found"
            )

        schedule = ScheduledReport(
            template_id=data.template_id,
            schedule=data.schedule,
            next_run=data.next_run,
            recipient_email=recipient_email,
            format=data.format,
            entity_id=entity_id,
        )
        db.add(schedule)
        await db.commit()
        await db.refresh(schedule)
        return _schedule_to_response(schedule)

    @staticmethod
    async def list_schedules(
        db: AsyncSession,
        *,
        entity_id: Optional[uuid.UUID] = None,
        is_active: Optional[bool] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ScheduledReportResponse], int]:
        """List this company's scheduled reports (Kolega SEC-R4).

        A schedule carries the recipient address its report is mailed to, so
        the list is scoped like the report itself. ``entity_id=None`` is the
        legacy NULL-scoped book, never "every company".
        """
        stmt = select(ScheduledReport)
        if entity_id is None:
            stmt = stmt.where(ScheduledReport.entity_id.is_(None))
        else:
            stmt = stmt.where(ScheduledReport.entity_id == entity_id)

        if is_active is not None:
            stmt = stmt.where(ScheduledReport.is_active == is_active)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(ScheduledReport.next_run).offset(offset).limit(limit)
        result = await db.execute(stmt)
        schedules = list(result.scalars().all())

        return [_schedule_to_response(s) for s in schedules], total

    @staticmethod
    async def get_schedule(
        db: AsyncSession,
        schedule_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[ScheduledReportResponse]:
        """Get one schedule inside ``entity_id``'s scope.

        Another company's schedule is reported as missing, exactly like a
        nonexistent id, so the lookup cannot be used to enumerate ids or
        read its recipient address.
        """
        sched = await db.get(ScheduledReport, schedule_id)
        if sched is None:
            return None
        if sched.entity_id != entity_id:
            return None
        return _schedule_to_response(sched)

    @staticmethod
    async def delete_schedule(
        db: AsyncSession,
        schedule_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> bool:
        """Delete one of this company's schedules.

        Returns True if deleted, False if it does not exist or belongs to
        another book (the caller cannot tell those apart).
        """
        sched = await db.get(ScheduledReport, schedule_id)
        if sched is None or sched.entity_id != entity_id:
            return False
        await db.delete(sched)
        await db.commit()
        return True
