"""Business logic for VAT Calculation & MTD Preview — VatService — Module 7."""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.transaction import Posting, Transaction, VATLine
from src.models.vat import VatAdjustment, VatPeriod, VatReturn
from src.validators.vat import (
    VatAdjustmentCreate,
    VatAdjustmentResponse,
    VatAuditEntry,
    VatAuditResponse,
    VatPeriodCreate,
    VatPeriodListResponse,
    VatPeriodResponse,
    VatReturnCalculationResponse,
    VatReturnResponse,
)

#: Distinguishes "the attribute is absent" (a session double that does not
#: model the column) from a real ``None`` (the legacy/unattributed scope).
_UNSET = object()


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------


class VatServiceError(Exception):
    """Base exception for VAT service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class VatPeriodNotFoundError(VatServiceError):
    """VAT period not found."""

    def __init__(self, period_id: uuid.UUID) -> None:
        super().__init__(f"VAT period '{period_id}' not found", status_code=404)


class VatReturnNotFoundError(VatServiceError):
    """VAT return not found."""

    def __init__(self, return_id: uuid.UUID) -> None:
        super().__init__(f"VAT return '{return_id}' not found", status_code=404)


class VatPeriodClosedError(VatServiceError):
    """Attempted to calculate on a closed period."""

    def __init__(self, period_id: uuid.UUID) -> None:
        super().__init__(f"VAT period '{period_id}' is already closed", status_code=422)


class VatFlatRateMissingError(VatServiceError):
    """Flat rate scheme specified without percentage."""

    def __init__(self) -> None:
        super().__init__(
            "flat_rate_percentage is required when scheme is 'flat_rate'",
            status_code=422,
        )


class VatBoxOutOfRangeError(VatServiceError):
    """Adjustment box number out of range."""

    def __init__(self, box_number: int) -> None:
        super().__init__(
            f"Box number must be between 1 and 9, got {box_number}",
            status_code=422,
        )


class VatReturnExistsError(VatServiceError):
    """One return per period: a concurrent insert lost the race.

    The database holds a unique constraint on ``vat_returns.period_id``;
    ``calculate_return`` amends the existing return in place, so this is
    raised only when two calculations raced and the loser would otherwise
    have appended a duplicate.
    """

    def __init__(self, period_id: uuid.UUID) -> None:
        super().__init__(
            f"A VAT return already exists for period '{period_id}'; "
            f"recalculate to amend it",
            status_code=409,
        )


class VatPeriodExistsError(VatServiceError):
    """A period for this company and date range already exists (Kolega M29).

    The unique index ``uq_vat_periods_entity_range`` is the backstop; this
    is the friendly form raised before the insert (and again if a concurrent
    create won the race), so a double-click answers 409 instead of 500.
    """

    def __init__(
        self,
        start_date: date,
        end_date: date,
        entity_id: Optional[uuid.UUID],
    ) -> None:
        scope = (
            f"company '{entity_id}'" if entity_id is not None else "the legacy scope"
        )
        super().__init__(
            f"A VAT period for {start_date.isoformat()}..{end_date.isoformat()} "
            f"already exists for {scope}",
            status_code=409,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def resolve_vat_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """Resolve the company a VAT operation acts on (Kolega M29).

    An explicit id must exist and be active (404 through
    :class:`VatServiceError`); omitting it means the single active entity,
    zero active entities means the legacy global scope (``None``), and
    several active entities is a 409 — the caller must name one rather than
    have a return silently pick a book.

    Delegates to the one F19/F20 resolver every other scoped module uses, so
    the "explicit id wins / single active / none / ambiguous" rule lives in
    one place. The lazy import keeps ``entity_service``'s import of
    ``validators.entity`` out of this module's import cycle.
    """
    from src.services.entity_service import (
        AmbiguousEntityError,
        EntityNotFoundError,
        require_active_entity,
        resolve_entity_scope,
    )

    if entity_id is not None:
        try:
            await require_active_entity(db, entity_id)
        except EntityNotFoundError as exc:
            raise VatServiceError(exc.message, status_code=exc.status_code) from exc
        return entity_id
    try:
        scope = await resolve_entity_scope(db)
    except AmbiguousEntityError as exc:
        raise VatServiceError(exc.message, status_code=exc.status_code) from exc
    if scope is None:
        from src.models.entity import Entity

        try:
            existing = await db.execute(select(Entity.id).limit(1))
            row = existing.scalar_one_or_none()
        except Exception as exc:  # noqa: BLE001 — surface, never fail open
            # Kolega VAT-2: "I could not check whether companies exist" is
            # not "there are no companies". The chat/MCP path must refuse an
            # unscoped read/write rather than serve one.
            raise VatServiceError(
                "Entity scope could not be resolved; select an entity "
                "before reading or writing VAT data",
                status_code=503,
            ) from exc
        # A real row is a UUID (or its string form on a driver that does not
        # honour the UUID type).  A session double's MagicMock is neither and
        # must not read as "companies exist".
        if isinstance(row, (uuid.UUID, str)):
            raise VatServiceError(
                "No active entity: select an entity before reading or "
                "writing VAT data",
                status_code=409,
            )
    return scope


def _scope_is(entity_id: Optional[uuid.UUID]):
    """SQL predicate for "rows in this company's book".

    ``None`` is the legacy/unattributed scope, NOT "every company": rows
    whose owner is unknown are never mixed into a company's answer, and a
    company's rows are never handed to an unscoped caller.
    """
    if entity_id is None:
        return VatPeriod.entity_id.is_(None)
    return VatPeriod.entity_id == entity_id


def _transaction_scope_is(entity_id: Optional[uuid.UUID]):
    """SQL predicate selecting transactions for a period's company."""
    if entity_id is None:
        return Transaction.entity_id.is_(None)
    return Transaction.entity_id == entity_id


async def _assert_calculate_scope(
    db: AsyncSession,
    period: VatPeriod,
    entity_id: Optional[uuid.UUID],
) -> None:
    """Authorise ``calculate_return`` before it reads or writes a period.

    An explicit scope must equal the period's company (404 otherwise, like a
    missing id). An OMITTED scope is the legacy/unattributed book, NOT "every
    company" (review finding 29): in a deployment that has company rows it
    must not calculate — or amend — a period owned by one. Only a deployment
    with no company rows at all keeps the legacy behaviour (a scoped period
    cannot exist there in a real database: the FK would have nulled it).

    The probe fails closed: "I could not check whether companies exist" is not
    "there are no companies". This mirrors ``resolve_vat_scope``.
    """
    if entity_id is not None:
        if period.entity_id != entity_id:
            raise VatPeriodNotFoundError(period.id)
        return
    if period.entity_id is None:
        return

    from src.models.entity import Entity

    try:
        existing = await db.execute(select(Entity.id).limit(1))
        row = existing.scalar_one_or_none()
    except Exception as exc:  # surface, never fail open
        raise VatServiceError(
            "Entity scope could not be resolved; select an entity before "
            "calculating a VAT return",
            status_code=503,
        ) from exc
    # A real row is a UUID (or its string form on a driver that does not
    # honour the UUID type). A session double's MagicMock is neither and
    # must not read as "companies exist".
    if isinstance(row, (uuid.UUID, str)):
        raise VatPeriodNotFoundError(period.id)


def _period_to_response(period: VatPeriod) -> VatPeriodResponse:
    """Map an ORM VatPeriod to a VatPeriodResponse."""
    return VatPeriodResponse.model_validate(period)


def _return_to_response(vr: VatReturn) -> VatReturnResponse:
    """Map an ORM VatReturn to a VatReturnResponse."""
    return VatReturnResponse.model_validate(vr)


def _adjustment_to_response(adj: VatAdjustment) -> VatAdjustmentResponse:
    """Map an ORM VatAdjustment to a VatAdjustmentResponse."""
    return VatAdjustmentResponse.model_validate(adj)


# ---------------------------------------------------------------------------
# VatService
# ---------------------------------------------------------------------------


class VatService:
    """Stateless service for VAT periods, 9-box calculations, and audit trails.

    Supports three VAT schemes:
    - standard: VAT on invoice date (transaction effective_date)
    - cash: VAT on payment date (transaction recorded_at)
    - flat_rate: simplified % of gross turnover
    """

    # ------------------------------------------------------------------
    # Create period
    # ------------------------------------------------------------------

    @staticmethod
    async def create_period(
        db: AsyncSession,
        data: VatPeriodCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> VatPeriodResponse:
        """Create a new VAT period for one company (Kolega M29).

        ``entity_id`` is the company whose book the period reports. An
        explicit id must name an active company; omitted resolves the single
        active entity, and several active entities is a 409 rather than a
        guess.

        Raises:
            VatFlatRateMissingError if scheme is flat_rate but no percentage provided.
            VatPeriodExistsError if the company already has this exact period.
        """
        if data.scheme == "flat_rate" and data.flat_rate_percentage is None:
            raise VatFlatRateMissingError()
        if data.start_date > data.end_date:
            # The table has the same CHECK; answering 422 here keeps a
            # reversed period from surfacing as a 500 (or, below, as a
            # misleading "already exists").
            raise VatServiceError(
                "start_date must be on or before end_date", status_code=422
            )

        scope = await resolve_vat_scope(db, entity_id)

        # One period per company and date range (uq_vat_periods_entity_range).
        # The check answers 409 before the insert; the unique index still
        # catches a concurrent create. Only a real id counts as an existing
        # period — a session double that ignores the predicate must not turn
        # a mock into a duplicate.
        existing_stmt = select(VatPeriod.id).where(
            VatPeriod.start_date == data.start_date,
            VatPeriod.end_date == data.end_date,
            _scope_is(scope),
        )
        result = await db.execute(existing_stmt)
        if isinstance(result.scalar_one_or_none(), uuid.UUID):
            raise VatPeriodExistsError(
                data.start_date, data.end_date, scope
            )

        period = VatPeriod(
            entity_id=scope,
            start_date=data.start_date,
            end_date=data.end_date,
            scheme=data.scheme,
            flat_rate_percentage=data.flat_rate_percentage,
        )
        db.add(period)
        try:
            await db.commit()
        except IntegrityError as exc:
            # A concurrent create won the unique index.
            await db.rollback()
            raise VatPeriodExistsError(
                data.start_date, data.end_date, scope
            ) from exc
        await db.refresh(period)
        return _period_to_response(period)

    # ------------------------------------------------------------------
    # List periods
    # ------------------------------------------------------------------

    @staticmethod
    async def list_periods(
        db: AsyncSession,
        *,
        status: Optional[str] = None,
        scheme: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[VatPeriodResponse], int]:
        """List VAT periods with optional filters. Returns (items, total_count).

        ``entity_id`` scopes the listing to one company (Kolega M29): an
        omitted scope keeps the legacy listing untouched, exactly as
        documents (053) and invoices (034) do. The count is filtered the same
        way, or pagination would advertise rows the caller did not ask for.
        """
        stmt = select(VatPeriod)

        if status:
            stmt = stmt.where(VatPeriod.status == status)
        if scheme:
            stmt = stmt.where(VatPeriod.scheme == scheme)
        if entity_id is not None:
            stmt = stmt.where(VatPeriod.entity_id == entity_id)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(VatPeriod.start_date.desc()).offset(offset).limit(limit)
        result = await db.execute(stmt)
        periods = list(result.scalars().all())

        return [_period_to_response(p) for p in periods], total

    # ------------------------------------------------------------------
    # Get period
    # ------------------------------------------------------------------

    @staticmethod
    async def _get_period(
        db: AsyncSession,
        period_id: uuid.UUID,
    ) -> VatPeriod:
        """Fetch a VatPeriod or raise VatPeriodNotFoundError."""
        period = await db.get(VatPeriod, period_id)
        if period is None:
            raise VatPeriodNotFoundError(period_id)
        return period

    # ------------------------------------------------------------------
    # Get return
    # ------------------------------------------------------------------

    @staticmethod
    async def _get_return(
        db: AsyncSession,
        return_id: uuid.UUID,
        entity_id: Optional[uuid.UUID] = None,
    ) -> VatReturn:
        """Fetch a VatReturn with relationships or raise VatReturnNotFoundError.

        ``entity_id`` scopes the read to one company (Kolega M29): another
        company's return answers 404, never its figures. ``None`` keeps the
        legacy unscoped read for a deployment or client with no company
        scope.

        Kolega VAT-3: a return's company is denormalised from its period, so
        the two must agree. ``vat_returns.entity_id`` and
        ``vat_periods.entity_id`` are independent ``ON DELETE SET NULL``
        foreign keys; if the return is detached from its period's company
        (an entity row removed underneath it) the row has been re-parented
        relative to its own statement and is refused (409) rather than served
        or amended.
        """
        vat_return = await db.get(
            VatReturn,
            return_id,
            options=[
                selectinload(VatReturn.adjustments),
                selectinload(VatReturn.period),
            ],
        )
        if vat_return is None:
            raise VatReturnNotFoundError(return_id)
        if vat_return.entity_id != entity_id:
            raise VatReturnNotFoundError(return_id)

        period = getattr(vat_return, "period", None)
        period_entity = (
            getattr(period, "entity_id", _UNSET)
            if period is not None
            else _UNSET
        )
        if period_entity is not _UNSET and period_entity != vat_return.entity_id:
            raise VatServiceError(
                "VAT return/period scope mismatch: the return is no longer "
                "attributed to its period's company (the entity row may have "
                "been removed); refusing to serve or amend it",
                status_code=409,
            )
        return vat_return

    # ------------------------------------------------------------------
    # Calculate 9-box return
    # ------------------------------------------------------------------

    @staticmethod
    async def calculate_return(
        db: AsyncSession,
        period_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> VatReturnCalculationResponse:
        """Calculate a 9-box VAT return for the given period.

        Queries the PERIOD'S OWN COMPANY's transactions within the date
        range and computes box figures based on VAT scheme (Kolega M29). A
        legacy period with no company sums only legacy (NULL-scoped)
        transactions — it never falls back to "every company's book", which
        is the defect this scope removes. ``entity_id`` is the caller's
        authorisation scope: a caller scoped to company A cannot calculate a
        period that belongs to company B (it answers 404, like a missing id).
        An OMITTED scope is not a wildcard either: when company rows exist it
        refuses a company-owned period rather than calculating (or amending)
        another book's return (review finding 29).

        Raises:
            VatPeriodNotFoundError if period does not exist (or is another
                company's).
            VatPeriodClosedError if period is closed.
        """
        period = await VatService._get_period(db, period_id)

        # Scope is enforced whether or not the caller named a company
        # (review finding 29): an omitted scope must not reach a company's
        # period in a deployment that has companies.
        await _assert_calculate_scope(db, period, entity_id)

        if period.status == "closed":
            raise VatPeriodClosedError(period_id)

        # Determine which date column to use based on scheme
        if period.scheme == "cash":
            date_column = Transaction.recorded_at
        else:
            # standard and flat_rate use effective_date (invoice date)
            date_column = Transaction.effective_date

        # Fetch the period's company's posted transactions within the range.
        # Reversed originals are INCLUDED: their compensating entry is in the
        # ledger too, so the pair nets to zero. Excluding the original would
        # restate the period (review finding 3).
        effective = func.coalesce(
            Transaction.effective_date, func.date(Transaction.recorded_at)
        )
        stmt = (
            select(Transaction)
            .options(
                selectinload(Transaction.postings)
                .selectinload(Posting.vat_lines),
                selectinload(Transaction.postings)
                .selectinload(Posting.account),
            )
            .where(
                Transaction.status.in_(("posted", "reversed")),
                date_column >= period.start_date,
                date_column <= period.end_date,
                # Kolega M29 — the missing predicate that summed every
                # company's books into one return.
                _transaction_scope_is(period.entity_id),
            )
        )
        result = await db.execute(stmt)
        transactions = list(result.scalars().all())

        if period.scheme == "flat_rate":
            boxes, entries = VatService._calculate_flat_rate(
                transactions, period
            )
        else:
            # Standard and cash both derive the boxes from the LEDGER. The
            # VATLine table has no production writer, so a VAT-line-driven
            # calculation always produced a nil return (review finding 1).
            boxes, entries = VatService._calculate_from_ledger(transactions)

        # Ensure box3 = box1 + box2, box5 = box3 - box4
        boxes["box3"] = boxes["box1"] + boxes["box2"]
        boxes["box5"] = boxes["box3"] - boxes["box4"]

        # One return per period (Finding 26). A repeat calculation AMENDS
        # the existing return in place: appending a second row would
        # double-count the period and split its adjustments across two
        # returns. ``period.returns`` is selectin-loaded by _get_period,
        # so this read costs no extra round trip. (A mocked period has no
        # instrumented collection — treated as "no returns yet".)
        loaded = getattr(period, "returns", None)
        returns = loaded if isinstance(loaded, list) else []
        if returns:
            vat_return = max(
                returns,
                key=lambda r: r.created_at
                or datetime.min.replace(tzinfo=timezone.utc),
            )
            # A filed return is HMRC's record. Recalculating used to
            # overwrite its boxes in place while `submission_id` stayed set,
            # so the local figures silently diverged from what was filed.
            # Refuse until an authorised correction reopens the period.
            if (
                getattr(vat_return, "submission_id", None) is not None
                or getattr(vat_return, "submitted_at", None) is not None
            ):
                raise VatServiceError(
                    "VAT return has been filed with HMRC; recalculation is "
                    "refused until the period is reopened with an authorised "
                    "correction",
                    status_code=409,
                )
            for box, value in boxes.items():
                setattr(vat_return, box, value)
            # The return is the period's statement, so its scope is the
            # period's scope (Kolega M29) — repaired on amendment too, for a
            # row created before this column existed.
            vat_return.entity_id = period.entity_id
        else:
            vat_return = VatReturn(
                period_id=period_id,
                entity_id=period.entity_id,
                **boxes,
            )
            db.add(vat_return)
            if isinstance(loaded, list):
                # Keep the in-session collection coherent so a repeat
                # calculation in the SAME session amends instead of
                # racing its own unique constraint.
                loaded.append(vat_return)
        try:
            await db.commit()
        except IntegrityError as exc:
            # A concurrent calculation inserted first; the unique
            # constraint on period_id is the backstop.
            await db.rollback()
            raise VatReturnExistsError(period_id) from exc
        await db.refresh(vat_return)

        # Build audit
        audit = VatAuditResponse(
            vat_return_id=vat_return.id,
            period=_period_to_response(period),
            entries=entries,
            summary=boxes,
        )

        return VatReturnCalculationResponse(
            vat_return=_return_to_response(vat_return),
            audit=audit,
        )

    # ------------------------------------------------------------------
    # Core calculation: from the ledger
    # ------------------------------------------------------------------

    OUTPUT_VAT_CODE = "2210"
    INPUT_VAT_CODE = "2220"

    @staticmethod
    def _audit_entry(
        txn: Transaction,
        posting: Posting,
        vat_type: str,
        vat_amount: int,
        net_amount: int,
        box_number: int,
    ) -> VatAuditEntry:
        account = posting.account
        return VatAuditEntry(
            source_type="ledger",
            source_id=posting.id,
            source_reference=txn.reference,
            description=txn.description,
            vat_type=vat_type,
            vat_rate=(account.vat_rate if account and account.vat_rate else "mixed"),
            amount=vat_amount,
            net_amount=net_amount,
            effective_date=txn.effective_date,
            box_number=box_number,
        )

    @staticmethod
    def _calculate_from_ledger(
        transactions: list[Transaction],
    ) -> tuple[dict[str, int], list[VatAuditEntry]]:
        """Derive the nine boxes from control-account movements.

        * box1 = net credit movement on 2210 (output VAT)
        * box4 = net debit movement on 2220 (input VAT)
        * box6 = net credit movement on Revenue accounts (sales excl VAT)
        * box7 = net debit movement on Expense accounts (purchases excl VAT)

        VAT boxes come from the LEDGER, not the VATLine table: nothing in
        production writes VATLine, so a table-driven return was always nil
        (review finding 1). Reversed originals are included — their
        compensating entry is in the ledger too, so the pair cancels.
        """
        box1 = box2 = box4 = box6 = box7 = box8 = box9 = 0
        entries: list[VatAuditEntry] = []

        for txn in transactions:
            sales_net = 0
            purchase_net = 0
            for posting in txn.postings:
                account = posting.account
                if account is None:
                    continue
                if account.category == "Revenue":
                    sales_net += posting.credit_amount - posting.debit_amount
                elif account.category == "Expense":
                    purchase_net += posting.debit_amount - posting.credit_amount

            box6 += sales_net
            box7 += purchase_net

            for posting in txn.postings:
                account = posting.account
                if account is None:
                    continue
                if account.code == VatService.OUTPUT_VAT_CODE:
                    amount = posting.credit_amount - posting.debit_amount
                    box1 += amount
                    entries.append(
                        VatService._audit_entry(
                            txn, posting, "output", amount, sales_net, 1
                        )
                    )
                elif account.code == VatService.INPUT_VAT_CODE:
                    amount = posting.debit_amount - posting.credit_amount
                    box4 += amount
                    entries.append(
                        VatService._audit_entry(
                            txn, posting, "input", amount, purchase_net, 4
                        )
                    )

        boxes = {
            "box1": box1,
            "box2": box2,
            "box3": 0,  # computed after
            "box4": box4,
            "box5": 0,  # computed after
            "box6": box6,
            "box7": box7,
            "box8": box8,
            "box9": box9,
        }
        return boxes, entries

    # ------------------------------------------------------------------
    # Core calculation: flat rate
    # ------------------------------------------------------------------

    @staticmethod
    def _calculate_flat_rate(
        transactions: list[Transaction],
        period: VatPeriod,
    ) -> tuple[dict[str, int], list[VatAuditEntry]]:
        """Calculate 9-box figures using flat rate scheme.

        For flat rate:
        - box1 = flat_rate_percentage * gross_turnover
        - box4 = 0 (no input VAT reclaim in flat rate)
        - box6 = gross_turnover
        - box7 = total purchases excl VAT
        """
        if period.flat_rate_percentage is None:
            raise VatFlatRateMissingError()

        ledger_boxes, entries = VatService._calculate_from_ledger(transactions)

        # Gross turnover = net sales (box6) + output VAT (box1).
        gross_turnover = ledger_boxes["box6"] + ledger_boxes["box1"]
        pct = Decimal(str(period.flat_rate_percentage))
        box1 = int(
            (Decimal(gross_turnover) * pct / Decimal(100)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
        boxes = {
            "box1": box1,
            "box2": 0,
            "box3": 0,  # computed after
            "box4": 0,  # no input VAT reclaim under the flat rate scheme
            "box5": 0,  # computed after
            "box6": gross_turnover,
            "box7": ledger_boxes["box7"],
            "box8": 0,
            "box9": 0,
        }
        return boxes, entries

    # ------------------------------------------------------------------
    # Get return
    # ------------------------------------------------------------------

    @staticmethod
    def _refuse_if_period_scope_differs(
        vat_return: VatReturn,
        period: Optional[VatPeriod],
    ) -> None:
        """Refuse a return whose company differs from its period's (VAT-3).

        ``vat_returns.entity_id`` is denormalised from the period; the two
        are independent ``ON DELETE SET NULL`` FKs. If they disagree the row
        was re-parented underneath its own statement, so it must not be
        served (409) — an unscoped ``get_return`` used to hand it back.
        """
        period_entity = (
            getattr(period, "entity_id", _UNSET)
            if period is not None
            else _UNSET
        )
        return_entity = getattr(vat_return, "entity_id", _UNSET)
        if period_entity is _UNSET or return_entity is _UNSET:
            return
        if period_entity != return_entity:
            raise VatServiceError(
                "VAT return/period scope mismatch: the return is no longer "
                "attributed to its period's company (the entity row may have "
                "been removed); refusing to serve it",
                status_code=409,
            )

    @staticmethod
    async def get_return(
        db: AsyncSession,
        return_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[VatReturnResponse]:
        """Return a single VAT return, or None if not found.

        ``entity_id`` scopes the read to one company (Kolega M29); another
        company's return is indistinguishable from a missing one. A return
        whose entity differs from its period's is refused (409), exactly as
        the write path's ``_get_return`` does.
        """
        vat_return = await db.get(
            VatReturn,
            return_id,
            options=[
                selectinload(VatReturn.adjustments),
                selectinload(VatReturn.period),
            ],
        )
        if vat_return is None:
            return None
        if vat_return.entity_id != entity_id:
            return None
        VatService._refuse_if_period_scope_differs(
            vat_return, getattr(vat_return, "period", None)
        )
        return _return_to_response(vat_return)

    @staticmethod
    async def get_return_for_period(
        db: AsyncSession,
        period_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[VatReturnResponse]:
        """The return calculated for this period, or None.

        A period holds at most one return (migration 019), so this is the
        bridge the chat tools need: callers name a period, the return id is
        what the adjustment and audit endpoints actually take.

        ``entity_id`` scopes the read to one company (Kolega M29).
        """
        stmt = (
            select(VatReturn)
            .where(VatReturn.period_id == period_id)
            .where(VatReturn.entity_id == entity_id)
            .options(
                selectinload(VatReturn.adjustments),
                selectinload(VatReturn.period),
            )
        )
        result = await db.execute(stmt)
        vat_return = result.scalars().first()
        if vat_return is None:
            return None
        if vat_return.entity_id != entity_id:
            # A session double that ignored the predicate still must not
            # hand another company's return back.
            return None
        VatService._refuse_if_period_scope_differs(
            vat_return, getattr(vat_return, "period", None)
        )
        return _return_to_response(vat_return)

    # ------------------------------------------------------------------
    # Add adjustment
    # ------------------------------------------------------------------

    @staticmethod
    async def add_adjustment(
        db: AsyncSession,
        return_id: uuid.UUID,
        data: VatAdjustmentCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> VatAdjustmentResponse:
        """Add a manual adjustment to one box of a VAT return.

        Updates the box value and records the adjustment for audit trail.
        ``entity_id`` scopes the write to one company (Kolega M29): an
        adjustment must not reach another book's return.

        Raises:
            VatReturnNotFoundError if return does not exist.
            VatBoxOutOfRangeError if box_number is not 1-9.
            VatServiceError (409) if the return has already been submitted:
                the filed 9-box figures are HMRC's record, and changing them
                locally afterwards would make the ledger disagree with the
                filing. An authorised correction reopens the period first.
        """
        vat_return = await VatService._get_return(db, return_id, entity_id)

        if getattr(vat_return, "submission_id", None) is not None:
            raise VatServiceError(
                "VAT return has been submitted to HMRC; adjustments are "
                "refused until the period is reopened with an authorised "
                "correction",
                status_code=409,
            )

        if data.box_number < 1 or data.box_number > 9:
            raise VatBoxOutOfRangeError(data.box_number)
        if data.box_number in (3, 5):
            # box3 = box1 + box2 and box5 = box3 - box4 are derived; an
            # adjustment written to them was silently overwritten by the next
            # recalculation (review finding 26).
            raise VatServiceError(
                "boxes 3 and 5 are derived (3 = 1 + 2, 5 = 3 - 4); "
                "adjust the input boxes instead",
                status_code=422,
            )

        # Get current box value
        box_attr = f"box{data.box_number}"
        amount_before = getattr(vat_return, box_attr)
        amount_after = amount_before + data.amount

        # Create adjustment record
        adjustment = VatAdjustment(
            vat_return_id=return_id,
            box_number=data.box_number,
            amount_before=amount_before,
            amount_after=amount_after,
            reason=data.reason,
            source_reference=data.source_reference,
        )
        db.add(adjustment)

        # Update the box value
        setattr(vat_return, box_attr, amount_after)

        # Recalculate dependent boxes
        vat_return.box3 = vat_return.box1 + vat_return.box2
        vat_return.box5 = vat_return.box3 - vat_return.box4

        await db.commit()
        await db.refresh(adjustment)

        return _adjustment_to_response(adjustment)

    # ------------------------------------------------------------------
    # Get audit trail
    # ------------------------------------------------------------------

    @staticmethod
    async def get_audit_trail(
        db: AsyncSession,
        return_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> VatAuditResponse:
        """Return the full audit trail for a VAT return.

        Includes period info, all source entries, and summary.
        ``entity_id`` scopes the read to one company (Kolega M29).

        Raises:
            VatReturnNotFoundError if return does not exist.
        """
        vat_return = await VatService._get_return(db, return_id, entity_id)

        # Get period
        period = await VatService._get_period(db, vat_return.period_id)

        # Collect entries from adjustments
        entries: list[VatAuditEntry] = []
        for adj in vat_return.adjustments:
            entries.append(
                VatAuditEntry(
                    source_type="adjustment",
                    source_id=adj.id,
                    source_reference=adj.source_reference,
                    description=f"Manual adjustment: {adj.reason}",
                    box_number=adj.box_number,
                    amount=adj.amount_after - adj.amount_before,
                    effective_date=None,
                )
            )

        # Summary: current box values
        summary = {
            "box1": vat_return.box1,
            "box2": vat_return.box2,
            "box3": vat_return.box3,
            "box4": vat_return.box4,
            "box5": vat_return.box5,
            "box6": vat_return.box6,
            "box7": vat_return.box7,
            "box8": vat_return.box8,
            "box9": vat_return.box9,
        }

        return VatAuditResponse(
            vat_return_id=vat_return.id,
            period=_period_to_response(period),
            entries=entries,
            summary=summary,
        )
