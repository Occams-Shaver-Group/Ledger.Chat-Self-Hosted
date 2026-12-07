"""F64-3c — period-end revaluation of open foreign receivables.

An invoice's AR was posted at the invoice-date rate (F64-3a). At a reporting
date the caller supplies the closing rate; the receivable is retranslated,
the unrealised difference is posted to 4910/5910, and the pair is reversed on
the first day of the next period so a later settlement (3b) still realises
against the invoice-date carrying amount.

There is no rate feed: every closing rate is the caller's fact, parsed exactly
by :mod:`src.services.fx`. The document is never touched — only AR moves.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.fx_revaluation import FxRevaluation
from src.models.invoice import CreditNote, Invoice, InvoiceSettlement
from src.services import fx

GAIN_CODE = "4910"
LOSS_CODE = "5910"


class FxRevaluationError(Exception):
    """A refusal of the revaluation run, by name."""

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


@dataclass
class RevaluationLine:
    invoice_id: uuid.UUID
    reference: Optional[str]
    currency: str
    carrying_base: int
    revalued_base: int
    fx_difference: int
    revaluation_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID


@dataclass
class RevaluationResult:
    period_end: date
    created: list[RevaluationLine] = field(default_factory=list)
    skipped: list[uuid.UUID] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=dict)


class FxRevaluationService:
    """The period-end batch: one open invoice, one closing rate, one pair."""

    @classmethod
    async def run(
        cls,
        db: AsyncSession,
        *,
        period_end: date,
        rates: dict[str, str],
        entity_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> RevaluationResult:
        """Revalue every open foreign invoice at ``period_end``.

        ``user_id`` is the authenticated actor. Revaluation journals are real
        ledger movements (4910/5910 against AR), so they pass the same
        approval gate as every other posting: a movement at or above the
        account's threshold needs an approved request. A caller with an actor
        gets one created for them; a caller without one is refused and told
        which draft journal to approve (Kolega SEC-R4).
        """
        parsed_rates: dict[str, int] = {}
        for currency, raw in rates.items():
            code = (currency or "").strip().upper()
            if not code:
                raise FxRevaluationError(
                    "a closing rate was given for an empty currency",
                    error_type="fx_rate_invalid",
                )
            try:
                parsed_rates[code] = fx.parse_rate_e8(raw)
            except fx.FxRateError as exc:
                raise FxRevaluationError(
                    f"closing rate for {code} is not usable: {exc.message}",
                    error_type=fx.FxRateError.code,
                ) from None
        if not parsed_rates:
            raise FxRevaluationError(
                "no closing rates were supplied; a revaluation needs the "
                "caller's rate for at least one currency.",
                error_type="fx_rate_required",
            )

        from src.services.invoice_service import InvoiceService

        scope = await InvoiceService._entity_scope_for(db, entity_id)
        candidates = await cls._open_invoices(
            db, scope, list(parsed_rates), period_end
        )

        result = RevaluationResult(period_end=period_end)
        already = await cls._already_revalued(
            db, [invoice.id for invoice in candidates], period_end
        )
        for invoice in candidates:
            if invoice.id in already:
                # This period's revaluation exists: a re-run reports it and
                # posts nothing (per-invoice idempotency).
                result.skipped.append(invoice.id)
                continue
            adjusted = await cls._revalue_one(
                db,
                invoice,
                period_end=period_end,
                closing_rate_e8=parsed_rates[invoice.currency.upper()],
                entity_id=scope,
                user_id=user_id,
            )
            if adjusted is None:
                result.skipped.append(invoice.id)
                continue
            result.created.append(adjusted)
            result.totals[adjusted.currency] = (
                result.totals.get(adjusted.currency, 0) + adjusted.fx_difference
            )
        return result

    @staticmethod
    async def _already_revalued(
        db: AsyncSession,
        invoice_ids: list[uuid.UUID],
        period_end: date,
    ) -> set[uuid.UUID]:
        if not invoice_ids:
            return set()
        return set(
            (
                await db.execute(
                    select(FxRevaluation.invoice_id).where(
                        FxRevaluation.period_end == period_end,
                        FxRevaluation.invoice_id.in_(invoice_ids),
                    )
                )
            ).scalars().all()
        )

    # -- selection ------------------------------------------------------

    @classmethod
    async def _open_invoices(
        cls,
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        currencies: list[str],
        period_end: date,
    ) -> list[Invoice]:
        # Legacy invoices have entity NULL; their journal is scoped to the
        # entity (3b), so include them the same way the cash-basis view does.
        from src.models.transaction import Transaction

        if entity_id is None:
            scope_filter = Invoice.entity_id.is_(None)
        else:
            # A legacy NULL-entity invoice belongs to this run only when its
            # journal was posted under this entity; otherwise its AR is not
            # on this entity's books at all.
            scoped_journals = select(Transaction.id).where(
                Transaction.entity_id == entity_id
            )
            scope_filter = or_(
                Invoice.entity_id == entity_id,
                and_(
                    Invoice.entity_id.is_(None),
                    Invoice.transaction_id.in_(scoped_journals),
                ),
            )
        stmt = (
            select(Invoice)
            .options(selectinload(Invoice.lines))
            .where(
                scope_filter,
                Invoice.currency.in_(currencies),
                Invoice.exchange_rate_e8.is_not(None),
                Invoice.status.in_(("sent", "viewed", "overdue", "paid")),
                Invoice.transaction_id.is_not(None),
                # Only items that existed at the reporting date.
                Invoice.issue_date <= period_end,
            )
        )
        invoices = list((await db.execute(stmt)).scalars().all())
        if not invoices:
            return []
        invoice_ids = [invoice.id for invoice in invoices]

        settled = set(
            (
                await db.execute(
                    select(InvoiceSettlement.invoice_id).where(
                        InvoiceSettlement.invoice_id.in_(invoice_ids)
                    )
                )
            ).scalars().all()
        )
        credited = set(
            (
                await db.execute(
                    select(CreditNote.invoice_id).where(
                        CreditNote.invoice_id.in_(invoice_ids)
                    )
                )
            ).scalars().all()
        )
        excluded = settled | credited
        return [invoice for invoice in invoices if invoice.id not in excluded]

    # -- one invoice ----------------------------------------------------

    @classmethod
    async def _revalue_one(
        cls,
        db: AsyncSession,
        invoice: Invoice,
        *,
        period_end: date,
        closing_rate_e8: int,
        entity_id: Optional[uuid.UUID],
        user_id: Optional[uuid.UUID] = None,
    ) -> Optional[RevaluationLine]:
        from src.models.entity import Entity
        from src.models.transaction import Transaction
        from src.services.coa_service import CoaService
        from src.services.invoice_service import InvoiceService
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionService,
        )
        from src.validators.transaction import PostingCreate, TransactionCreate

        scope = entity_id
        if scope is None:
            scope = await InvoiceService._invoice_entity_scope(db, invoice)
        ar_account = await CoaService.get_account_by_code(
            db, "1100", entity_id=scope
        )
        journal = await db.get(
            Transaction,
            invoice.transaction_id,
            options=[selectinload(Transaction.postings)],
        )
        if journal is None or journal.status != "posted":
            # An open invoice with an unposted journal is a row written
            # outside the service; it cannot be measured.
            return None
        carrying = 0
        if ar_account is not None:
            carrying = sum(
                posting.debit_amount - posting.credit_amount
                for posting in journal.postings
                if posting.account_id == ar_account.id
            )
        if ar_account is None or carrying <= 0:
            raise FxRevaluationError(
                f"invoice {invoice.id} journal has no receivable to revalue.",
                error_type="invoice_journal_malformed",
            )

        revalued = fx.translate(invoice.total, closing_rate_e8)
        difference = revalued - carrying
        if difference == 0:
            return None

        gain = difference > 0
        code = GAIN_CODE if gain else LOSS_CODE
        fx_account = await CoaService.get_account_by_code(
            db, code, entity_id=scope
        )
        expected = ("Revenue", "Revenue") if gain else ("Expense", "Expense")
        if fx_account is None or (fx_account.category, fx_account.type) != expected:
            raise FxRevaluationError(
                f"the chart of accounts needs the unrealised "
                f"{'gain' if gain else 'loss'} account {code} as "
                f"{expected[0]}/{expected[1]}; add it and re-run.",
                error_type="fx_revaluation_account_missing",
            )

        reference = invoice.reference or str(invoice.id)
        amount = abs(difference)
        if gain:
            legs = [
                (ar_account.id, amount, 0, "Revaluation — AR"),
                (fx_account.id, 0, amount, "Revaluation — Unrealised gain"),
            ]
        else:
            legs = [
                (ar_account.id, 0, amount, "Revaluation — AR"),
                (fx_account.id, amount, 0, "Revaluation — Unrealised loss"),
            ]

        entity = await db.get(Entity, scope) if scope is not None else None
        stored = getattr(entity, "currency", None) if entity is not None else None
        base_currency = (
            journal.base_currency
            or (
                stored.strip().upper()
                if isinstance(stored, str) and stored.strip()
                else "GBP"
            )
        )

        def journal_postings(swapped: bool) -> list[Any]:
            return [
                PostingCreate(
                    account_id=account_id,
                    debit_amount=credit if swapped else debit,
                    credit_amount=debit if swapped else credit,
                    description=description,
                )
                for account_id, debit, credit, description in legs
            ]

        revaluation_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"fx-revaluation:{invoice.id}:{period_end.isoformat()}:revaluation",
        )
        reversal_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"fx-revaluation:{invoice.id}:{period_end.isoformat()}:reversal",
        )
        revaluation_tx = await cls._ensure_journal(
            db,
            invoice=invoice,
            description=f"Revaluation of {reference} at {period_end.isoformat()}",
            effective_date=period_end,
            postings=journal_postings(swapped=False),
            currency=base_currency,
            entity_id=scope,
            key=revaluation_key,
            expected_total=amount,
            user_id=user_id,
        )
        reversal_tx = await cls._ensure_journal(
            db,
            invoice=invoice,
            description=(
                f"Reversal of {reference} revaluation at "
                f"{period_end.isoformat()}"
            ),
            effective_date=period_end + timedelta(days=1),
            postings=journal_postings(swapped=True),
            currency=base_currency,
            entity_id=scope,
            key=reversal_key,
            expected_total=amount,
            user_id=user_id,
        )

        row = FxRevaluation(
            invoice_id=invoice.id,
            entity_id=scope,
            period_end=period_end,
            currency=invoice.currency.upper(),
            closing_rate_e8=closing_rate_e8,
            carrying_base=carrying,
            revalued_base=revalued,
            fx_difference=difference,
            revaluation_transaction_id=revaluation_tx.id,
            reversal_transaction_id=reversal_tx.id,
        )
        db.add(row)
        try:
            await db.commit()
        except IntegrityError:
            # A concurrent batch inserted this invoice+period first. The
            # journals are shared by their deterministic keys, so the stored
            # row is the truth; report the invoice as skipped.
            await db.rollback()
            stored_row = (
                await db.execute(
                    select(FxRevaluation).where(
                        FxRevaluation.invoice_id == invoice.id,
                        FxRevaluation.period_end == period_end,
                    )
                )
            ).scalar_one_or_none()
            if isinstance(stored_row, FxRevaluation):
                return None
            raise
        await db.refresh(row)

        return RevaluationLine(
            invoice_id=invoice.id,
            reference=invoice.reference,
            currency=row.currency,
            carrying_base=carrying,
            revalued_base=revalued,
            fx_difference=difference,
            revaluation_transaction_id=revaluation_tx.id,
            reversal_transaction_id=reversal_tx.id,
        )

    @classmethod
    async def _ensure_journal(
        cls,
        db: AsyncSession,
        *,
        invoice: Invoice,
        description: str,
        effective_date: date,
        postings: list[Any],
        currency: str,
        entity_id: Optional[uuid.UUID],
        key: uuid.UUID,
        expected_total: int,
        user_id: Optional[uuid.UUID] = None,
    ):
        """Post a deterministic journal, or reuse it if a crash left it.

        The reuse is validated: same date and same total, or a named 409 —
        a retry with a different closing rate must never relabel a journal
        that is already on the books.

        Posting goes through the approval gate (Kolega SEC-R4): the closing
        rate is caller-supplied, so the journal amount is caller-controlled
        and must not be releasable by one signature. Above the account's
        threshold the draft needs an approved request covering its amount;
        with an actor one is created/checked here, and without one the run is
        refused with the draft's id so it can be put through approval.
        """
        from src.models.transaction import Transaction
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionService,
        )
        from src.validators.transaction import TransactionCreate

        from sqlalchemy.exc import IntegrityError

        existing = (
            await db.execute(
                select(Transaction)
                .where(Transaction.idempotency_key == key)
                .options(selectinload(Transaction.postings))
            )
        ).scalar_one_or_none()
        if existing is None:
            try:
                existing = await TransactionService.create_transaction(
                    db,
                    TransactionCreate(
                        description=description,
                        contact_id=invoice.contact_id,
                        currency=currency,
                        effective_date=effective_date,
                        postings=postings,
                        idempotency_key=key,
                    ),
                    entity_id=entity_id,
                )
            except IdempotencyConflictError as exc:
                existing = (
                    await db.execute(
                        select(Transaction)
                        .where(Transaction.id == exc.existing_transaction_id)
                        .options(selectinload(Transaction.postings))
                    )
                ).scalar_one_or_none()
            except IntegrityError:
                # A concurrent batch won the deterministic-key race.
                await db.rollback()
                existing = (
                    await db.execute(
                        select(Transaction)
                        .where(Transaction.idempotency_key == key)
                        .options(selectinload(Transaction.postings))
                    )
                ).scalar_one_or_none()
        if existing is None:
            raise FxRevaluationError(
                f"the revaluation journal for invoice {invoice.id} could not "
                "be created or reused.",
                status_code=409,
                error_type="fx_revaluation_conflict",
            )
        expected_legs = sorted(
            (
                posting.account_id,
                posting.debit_amount,
                posting.credit_amount,
            )
            for posting in postings
        )
        actual_legs = sorted(
            (
                posting.account_id,
                posting.debit_amount,
                posting.credit_amount,
            )
            for posting in getattr(existing, "postings", []) or []
        )
        if (
            existing.effective_date != effective_date
            or (existing.total_amount or 0) != expected_total
            or actual_legs != expected_legs
        ):
            raise FxRevaluationError(
                f"a revaluation journal already exists for invoice "
                f"{invoice.id} on {existing.effective_date} with "
                f"{existing.total_amount}; this run computed {expected_total} "
                f"on {effective_date}. Refusing to relabel an existing entry.",
                status_code=409,
                error_type="fx_revaluation_conflict",
            )
        if existing.status == "draft":
            await cls._require_posting_approval(
                db,
                transaction_id=existing.id,
                magnitude=abs(int(expected_total)),
                user_id=user_id,
            )
            await TransactionService.post_transaction(
                db, existing.id, entity_id=entity_id
            )
        return existing

    @staticmethod
    async def _require_posting_approval(
        db: AsyncSession,
        *,
        transaction_id: uuid.UUID,
        magnitude: int,
        user_id: Optional[uuid.UUID],
    ) -> None:
        """Refuse to post a threshold-crossing revaluation without approval.

        The same rule as every other posting path (``ensure_approved``), kept
        here as an explicit coverage check as well because this service can be
        called without an actor: an approved request must cover the movement.
        A pending request is not enough, and a smaller approval does not
        release a larger journal (SEC-F1).
        """
        from src.models.approval import ApprovalRequest
        from src.services.approval_service import AUTO_APPROVE_THRESHOLD

        if magnitude < AUTO_APPROVE_THRESHOLD:
            return

        if user_id is not None:
            from src.services.orchestrator import (
                ApprovalRequiredError,
                ensure_approved,
            )

            try:
                await ensure_approved(db, transaction_id, user_id)
            except ApprovalRequiredError as exc:
                raise FxRevaluationError(
                    f"revaluation journal {transaction_id} needs approval "
                    f"request {exc.approval_id} to be decided before it can "
                    "post.",
                    status_code=409,
                    error_type="fx_revaluation_approval_required",
                ) from None
            return

        result = await db.execute(
            select(ApprovalRequest)
            .where(ApprovalRequest.transaction_id == transaction_id)
            .order_by(ApprovalRequest.created_at.desc())
        )
        request = result.scalars().first()
        stated = getattr(request, "threshold_amount", None)
        if (
            request is not None
            and getattr(request, "status", None) == "approved"
            and isinstance(stated, int)
            and stated >= magnitude
        ):
            return

        raise FxRevaluationError(
            f"revaluation journal {transaction_id} moves {magnitude}p, at or "
            f"above the {AUTO_APPROVE_THRESHOLD}p approval threshold, and has "
            "no approved request covering it. Approve that draft transaction "
            "and re-run.",
            status_code=409,
            error_type="fx_revaluation_approval_required",
        )
