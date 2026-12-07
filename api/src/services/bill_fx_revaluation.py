"""F64-3c-2 — period-end revaluation of open foreign supplier bills (AP).

A bill's AP was posted at the bill-date rate (F64-3a). At a reporting date
the caller supplies the closing rate; the payable is retranslated, the
unrealised difference is posted to 5910 (loss) or 4910 (gain), and the pair
is reversed on the first day of the next period so a later settlement
(F64-3b-2) still realises against the bill-date carrying amount.

Openness is asked of the settlement view: a bill is open when the cash-basis
engine shows it as an AP document with ``outstanding == gross`` at
``period_end`` — no explicit allocation and no FIFO payment applied. A bill
settled after the reporting date is still open at that date and is revalued.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.bill_fx_revaluation import BillFxRevaluation
from src.models.transaction import Transaction
from src.services import fx
from src.services.bill_settlement import AP_CODE

GAIN_CODE = "4910"
LOSS_CODE = "5910"


class BillFxRevaluationError(Exception):
    """A refusal of the bill revaluation run, by name."""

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
class BillRevaluationLine:
    bill_transaction_id: uuid.UUID
    reference: Optional[str]
    currency: str
    carrying_base: int
    revalued_base: int
    fx_difference: int
    revaluation_transaction_id: uuid.UUID
    reversal_transaction_id: uuid.UUID


@dataclass
class BillRevaluationResult:
    period_end: date
    created: list[BillRevaluationLine] = field(default_factory=list)
    skipped: list[uuid.UUID] = field(default_factory=list)
    totals: dict[str, int] = field(default_factory=dict)


class BillFxRevaluationService:
    """The period-end batch: one open bill, one closing rate, one pair."""

    @classmethod
    async def run(
        cls,
        db: AsyncSession,
        *,
        period_end: date,
        rates: dict[str, str],
        entity_id: Optional[uuid.UUID] = None,
        user_id: Optional[uuid.UUID] = None,
    ) -> BillRevaluationResult:
        parsed_rates: dict[str, int] = {}
        for currency, raw in rates.items():
            code = (currency or "").strip().upper()
            if not code:
                raise BillFxRevaluationError(
                    "a closing rate was given for an empty currency",
                    error_type="fx_rate_invalid",
                )
            try:
                parsed_rates[code] = fx.parse_rate_e8(raw)
            except fx.FxRateError as exc:
                raise BillFxRevaluationError(
                    f"closing rate for {code} is not usable: {exc.message}",
                    error_type=fx.FxRateError.code,
                ) from None
        if not parsed_rates:
            raise BillFxRevaluationError(
                "no closing rates were supplied; a revaluation needs the "
                "caller's rate for at least one currency.",
                error_type="fx_rate_required",
            )

        from src.models.entity import Entity
        from src.services.coa_service import CoaService
        from src.services.invoice_service import InvoiceService

        scope = await InvoiceService._entity_scope_for(db, entity_id)
        if scope is None:
            raise BillFxRevaluationError(
                "a supplier bill belongs to an entity; no active entity "
                "exists, so there is nothing to revalue.",
                error_type="fx_revaluation_no_entity",
            )
        entity = await db.get(Entity, scope)
        stored = getattr(entity, "currency", None) if entity is not None else None
        base_currency = (
            stored.strip().upper()
            if isinstance(stored, str) and stored.strip()
            else "GBP"
        )

        candidates = await cls._candidates(
            db, scope, parsed_rates, base_currency
        )
        if candidates:
            ap = await CoaService.get_account_by_code(
                db, AP_CODE, entity_id=scope
            )
            if ap is None or (ap.category, ap.type) != (
                "Liability",
                "CurrentLiability",
            ):
                raise BillFxRevaluationError(
                    "the chart of accounts has no AP control account 2000 "
                    "(Liability/CurrentLiability), so foreign bills cannot be "
                    "revalued in this entity.",
                    error_type="fx_revaluation_account_missing",
                )

        result = BillRevaluationResult(period_end=period_end)
        if not candidates:
            return result

        from src.services.cash_basis import CashBasisService

        view = await CashBasisService.recognise(db, entity, period_end)
        bill_documents = {
            doc.transaction_id
            for doc in view.documents
            if doc.side == "AP" and doc.kind == "bill" and doc.gross > 0
        }
        open_bills = {
            doc.transaction_id
            for doc in view.documents
            if doc.transaction_id in bill_documents
            and doc.outstanding == doc.gross
        }
        candidates = [txn for txn in candidates if txn.id in bill_documents]
        already = await cls._already_revalued(
            db, [txn.id for txn in candidates], period_end
        )
        for bill in candidates:
            if bill.id not in open_bills or bill.id in already:
                result.skipped.append(bill.id)
                continue
            adjusted = await cls._revalue_one(
                db,
                bill,
                period_end=period_end,
                closing_rate_e8=parsed_rates[bill.currency.upper()],
                entity_id=scope,
                base_currency=base_currency,
                user_id=user_id,
            )
            if adjusted is None:
                result.skipped.append(bill.id)
                continue
            result.created.append(adjusted)
            result.totals[adjusted.currency] = (
                result.totals.get(adjusted.currency, 0) + adjusted.fx_difference
            )
        return result

    @staticmethod
    async def _candidates(
        db: AsyncSession,
        entity_id: Optional[uuid.UUID],
        rates: dict[str, int],
        base_currency: str,
    ) -> list[Transaction]:
        stmt = select(Transaction).where(
            Transaction.status == "posted",
            Transaction.currency.in_(list(rates)),
            Transaction.currency != base_currency,
            Transaction.exchange_rate_e8.is_not(None),
        )
        if entity_id is None:
            stmt = stmt.where(Transaction.entity_id.is_(None))
        else:
            stmt = stmt.where(Transaction.entity_id == entity_id)
        return list((await db.execute(stmt)).scalars().all())

    @staticmethod
    async def _already_revalued(
        db: AsyncSession,
        bill_ids: list[uuid.UUID],
        period_end: date,
    ) -> set[uuid.UUID]:
        if not bill_ids:
            return set()
        return set(
            (
                await db.execute(
                    select(BillFxRevaluation.bill_transaction_id).where(
                        BillFxRevaluation.period_end == period_end,
                        BillFxRevaluation.bill_transaction_id.in_(bill_ids),
                    )
                )
            ).scalars().all()
        )

    # -- one bill -------------------------------------------------------

    @classmethod
    async def _revalue_one(
        cls,
        db: AsyncSession,
        bill: Transaction,
        *,
        period_end: date,
        closing_rate_e8: int,
        entity_id: Optional[uuid.UUID],
        base_currency: str,
        user_id: Optional[uuid.UUID] = None,
    ) -> Optional[BillRevaluationLine]:
        from src.services.coa_service import CoaService
        from src.services.transaction_service import (
            TransactionNotDraftError,
            TransactionService,
            TransactionServiceError,
        )
        from src.validators.transaction import PostingCreate, TransactionCreate

        bill = (
            await db.execute(
                select(Transaction)
                .where(Transaction.id == bill.id)
                .options(selectinload(Transaction.postings))
            )
        ).scalar_one()
        ap_account = await CoaService.get_account_by_code(
            db, AP_CODE, entity_id=entity_id
        )
        carrying = 0
        if ap_account is not None:
            carrying = sum(
                posting.credit_amount - posting.debit_amount
                for posting in bill.postings
                if posting.account_id == ap_account.id
            )
        if ap_account is None or carrying <= 0:
            raise BillFxRevaluationError(
                f"bill {bill.id} journal has no payable to revalue.",
                error_type="bill_journal_malformed",
            )

        if not bill.total_amount:
            raise BillFxRevaluationError(
                f"bill {bill.id} has no document total; its payable cannot be "
                "retranslated. Record the bill's total and re-run.",
                error_type="bill_journal_malformed",
            )
        revalued = fx.translate(bill.total_amount, closing_rate_e8)
        difference = revalued - carrying
        if difference == 0:
            return None

        # A payable rising in base is a loss (cash will leave); falling is a
        # gain. This is the mirror of the 3c receivable sign.
        loss = difference > 0
        code = LOSS_CODE if loss else GAIN_CODE
        fx_account = await CoaService.get_account_by_code(
            db, code, entity_id=entity_id
        )
        expected = ("Expense", "Expense") if loss else ("Revenue", "Revenue")
        if fx_account is None or (fx_account.category, fx_account.type) != expected:
            raise BillFxRevaluationError(
                f"the chart of accounts needs the unrealised "
                f"{'loss' if loss else 'gain'} account {code} as "
                f"{expected[0]}/{expected[1]}; add it and re-run.",
                error_type="fx_revaluation_account_missing",
            )

        reference = bill.reference or str(bill.id)
        base_currency = bill.base_currency or base_currency
        amount = abs(difference)
        if loss:
            legs = [
                (ap_account.id, 0, amount, "Revaluation — AP"),
                (fx_account.id, amount, 0, "Revaluation — Unrealised loss"),
            ]
        else:
            legs = [
                (ap_account.id, amount, 0, "Revaluation — AP"),
                (fx_account.id, 0, amount, "Revaluation — Unrealised gain"),
            ]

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
            f"fx-bill-revaluation:{bill.id}:{period_end.isoformat()}:revaluation",
        )
        reversal_key = uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"fx-bill-revaluation:{bill.id}:{period_end.isoformat()}:reversal",
        )
        revaluation_tx = await cls._ensure_journal(
            db,
            description=f"Revaluation of {reference} at {period_end.isoformat()}",
            effective_date=period_end,
            postings=journal_postings(swapped=False),
            currency=base_currency,
            contact_id=bill.contact_id,
            counterparty_required=bool(bill.counterparty_required),
            entity_id=entity_id,
            key=revaluation_key,
            expected_total=amount,
            bill_id=bill.id,
            user_id=user_id,
        )
        reversal_tx = await cls._ensure_journal(
            db,
            description=(
                f"Reversal of {reference} revaluation at "
                f"{period_end.isoformat()}"
            ),
            effective_date=period_end + timedelta(days=1),
            postings=journal_postings(swapped=True),
            currency=base_currency,
            contact_id=bill.contact_id,
            counterparty_required=bool(bill.counterparty_required),
            entity_id=entity_id,
            key=reversal_key,
            expected_total=amount,
            bill_id=bill.id,
            user_id=user_id,
        )

        row = BillFxRevaluation(
            bill_transaction_id=bill.id,
            entity_id=entity_id,
            period_end=period_end,
            currency=bill.currency.upper(),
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
            # A concurrent batch inserted this bill+period first; report it
            # as skipped (the journals are shared by their deterministic keys).
            await db.rollback()
            stored_row = (
                await db.execute(
                    select(BillFxRevaluation).where(
                        BillFxRevaluation.bill_transaction_id == bill.id,
                        BillFxRevaluation.period_end == period_end,
                    )
                )
            ).scalar_one_or_none()
            if isinstance(stored_row, BillFxRevaluation):
                return None
            raise
        await db.refresh(row)

        return BillRevaluationLine(
            bill_transaction_id=bill.id,
            reference=bill.reference,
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
        description: str,
        effective_date: date,
        postings: list[Any],
        currency: str,
        contact_id: Optional[uuid.UUID],
        counterparty_required: bool,
        entity_id: Optional[uuid.UUID],
        key: uuid.UUID,
        expected_total: int,
        bill_id: uuid.UUID,
        user_id: Optional[uuid.UUID] = None,
    ):
        """Post a deterministic journal, or reuse it if a crash left it.

        The reuse is validated: same date, total and legs, or a named 409 —
        a retry with a different closing rate must never relabel a journal
        already on the books.
        """
        from src.services.transaction_service import (
            IdempotencyConflictError,
            TransactionNotDraftError,
            TransactionService,
        )
        from src.validators.transaction import TransactionCreate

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
                        contact_id=contact_id,
                        counterparty_required=counterparty_required,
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
                await db.rollback()
                existing = (
                    await db.execute(
                        select(Transaction)
                        .where(Transaction.idempotency_key == key)
                        .options(selectinload(Transaction.postings))
                    )
                ).scalar_one_or_none()
            except TransactionServiceError as exc:
                raise BillFxRevaluationError(
                    exc.message,
                    status_code=exc.status_code,
                    error_type="fx_bill_revaluation_refused",
                ) from exc
        if existing is None:
            raise BillFxRevaluationError(
                f"the revaluation journal for bill {bill_id} could not be "
                "created or reused.",
                status_code=409,
                error_type="fx_bill_revaluation_conflict",
            )
        expected_legs = sorted(
            (posting.account_id, posting.debit_amount, posting.credit_amount)
            for posting in postings
        )
        actual_legs = sorted(
            (posting.account_id, posting.debit_amount, posting.credit_amount)
            for posting in getattr(existing, "postings", []) or []
        )
        if (
            existing.effective_date != effective_date
            or (existing.total_amount or 0) != expected_total
            or actual_legs != expected_legs
        ):
            raise BillFxRevaluationError(
                f"a bill revaluation journal already exists for bill "
                f"{bill_id} on {existing.effective_date} with "
                f"{existing.total_amount}; this run computed {expected_total} "
                f"on {effective_date}. Refusing to relabel an existing entry.",
                status_code=409,
                error_type="fx_bill_revaluation_conflict",
            )
        if existing.status == "draft":
            # Same approval gate as every posting path: a threshold-crossing
            # revaluation needs a decided request covering it.  The AR
            # implementation owns the rule, so reuse it and re-stamp the
            # error as this resource's.
            from src.services.fx_revaluation import (
                FxRevaluationError,
                FxRevaluationService,
            )

            if user_id is not None:
                # An actor-less internal run keeps the legacy system path
                # (the same attribution-only bypass ensure_approved grants);
                # every HTTP revaluation carries a real user and is gated.
                try:
                    await FxRevaluationService._require_posting_approval(
                        db,
                        transaction_id=existing.id,
                        magnitude=abs(int(expected_total)),
                        user_id=user_id,
                    )
                except FxRevaluationError as exc:
                    raise BillFxRevaluationError(
                        exc.message,
                        status_code=exc.status_code,
                        error_type=(
                            "fx_bill_revaluation_approval_required"
                        ),
                    ) from None
            try:
                await TransactionService.post_transaction(
                    db, existing.id, entity_id=entity_id
                )
            except TransactionNotDraftError:
                existing = await db.get(Transaction, existing.id)
        return existing
