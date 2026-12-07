"""F64-3b-2 — settle a foreign supplier bill and post the realised difference.

A supplier bill is a posted transaction that credits the AP control account
(``2000``) with expense/direct-cost legs; there is no bill table. The bill
journal carried AP at the bill-date rate (F64-3a); the bank pays base money.
The entry is DR AP ``ap_base``; CR bank ``amount_base``; the signed
difference to Exchange Gain (``4900``) or Exchange Loss (``5900``). One full
settlement per bill; a retry reuses the deterministic payment and returns the
stored allocation instead of posting twice.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.bill_settlement import BillSettlement
from src.models.entity import Entity
from src.models.transaction import Transaction
from src.services.coa_service import CoaService
from src.services.transaction_service import (
    IdempotencyConflictError,
    TransactionNotDraftError,
    TransactionService,
    TransactionServiceError,
)
from src.validators.transaction import (
    BillSettle,
    BillSettlementResponse,
    PostingCreate,
    TransactionCreate,
)

AP_CODE = "2000"
GAIN_CODE = "4900"
LOSS_CODE = "5900"

_PNL_CATEGORIES = ("Expense", "DirectCost")


class BillSettlementError(Exception):
    """A refusal that names the rule and the business term it breaks."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 422,
        error_type: str = "bill_settlement_refused",
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_type = error_type


def _to_response(row: BillSettlement) -> BillSettlementResponse:
    return BillSettlementResponse(
        id=row.id,
        bill_transaction_id=row.bill_transaction_id,
        payment_transaction_id=row.payment_transaction_id,
        amount_base=row.amount_base,
        ap_base=row.ap_base,
        fx_difference=row.fx_difference,
        settled_on=row.settled_on,
    )


class BillSettlementService:
    """F64-3b-2 — the AP mirror of the invoice settlement."""

    @staticmethod
    async def _load_bill(
        db: AsyncSession, bill_id: uuid.UUID
    ) -> Transaction:
        bill = (
            await db.execute(
                select(Transaction)
                .where(Transaction.id == bill_id)
                .options(selectinload(Transaction.postings))
                .with_for_update()
            )
        ).scalar_one_or_none()
        if bill is None:
            raise BillSettlementError(
                f"No transaction {bill_id} exists; a bill is a posted "
                "transaction.",
                status_code=404,
                error_type="bill_not_found",
            )
        return bill

    @staticmethod
    async def _base_currency(db: AsyncSession, bill: Transaction) -> str:
        stored = None
        if bill.entity_id is not None:
            entity = await db.get(Entity, bill.entity_id)
            stored = getattr(entity, "currency", None) if entity is not None else None
        return (
            bill.base_currency
            or (
                stored.strip().upper()
                if isinstance(stored, str) and stored.strip()
                else "GBP"
            )
        )

    @classmethod
    async def _check_bill(
        cls, db: AsyncSession, bill: Transaction
    ) -> tuple[uuid.UUID, "object", int]:
        """Apply the identity rule; return (entity_id, ap_account, ap_base)."""
        if bill.status == "reversed":
            raise BillSettlementError(
                f"Transaction {bill.id} was reversed; there is no payable left "
                "to settle.",
                status_code=422,
                error_type="bill_reversed",
            )
        if bill.status != "posted":
            raise BillSettlementError(
                f"Transaction {bill.id} is {bill.status!r}; a bill must be "
                "posted before it can be settled.",
                status_code=422,
                error_type="bill_not_posted",
            )
        if bill.entity_id is None:
            raise BillSettlementError(
                f"Transaction {bill.id} has no entity scope; a foreign bill "
                "cannot be settled without one.",
                status_code=422,
                error_type="bill_not_a_bill",
            )

        payment_row = (
            await db.execute(
                select(BillSettlement).where(
                    BillSettlement.payment_transaction_id == bill.id
                )
            )
        ).scalar_one_or_none()
        if payment_row is not None:
            raise BillSettlementError(
                f"Transaction {bill.id} is itself the payment of bill "
                f"{payment_row.bill_transaction_id}; it is cash, not a bill.",
                status_code=422,
                error_type="bill_is_settlement",
            )

        ap = await CoaService.get_account_by_code(
            db, AP_CODE, entity_id=bill.entity_id
        )
        if ap is None or (ap.category, ap.type) != (
            "Liability",
            "CurrentLiability",
        ):
            raise BillSettlementError(
                "the chart of accounts has no AP control account 2000 "
                "(Liability/CurrentLiability), so a bill cannot be identified "
                "in this entity.",
                status_code=422,
                error_type="bill_not_a_bill",
            )

        postings = list(bill.postings)
        ap_credit = sum(
            p.credit_amount - p.debit_amount
            for p in postings
            if p.account_id == ap.id
        )
        has_pnl_leg = any(
            p.account is not None and p.account.category in _PNL_CATEGORIES
            for p in postings
        )
        if ap_credit == 0:
            raise BillSettlementError(
                f"Transaction {bill.id} nets to zero on AP 2000; there is no "
                "payable to clear.",
                status_code=422,
                error_type="bill_payable_malformed",
            )
        if ap_credit < 0 or not has_pnl_leg:
            raise BillSettlementError(
                f"Transaction {bill.id} is not a supplier bill: it must credit "
                "AP 2000 and carry at least one expense or direct-cost leg.",
                status_code=422,
                error_type="bill_not_a_bill",
            )

        base = await cls._base_currency(db, bill)
        foreign = (bill.currency or base).upper() != base
        if not foreign:
            raise BillSettlementError(
                f"Transaction {bill.id} is in the entity's own currency, so "
                "there is no carrying difference to realise — record an "
                "ordinary payment instead.",
                status_code=422,
                error_type="fx_settlement_requires_foreign",
            )
        if getattr(bill, "exchange_rate_e8", None) is None:
            raise BillSettlementError(
                f"Transaction {bill.id} is recorded in {bill.currency} with no "
                "exchange rate, so there is no base payable to clear. Backfill "
                "the bill's rate first; an ordinary payment cannot realise a "
                "difference the journal never carried.",
                status_code=422,
                error_type="bill_missing_exchange_rate",
            )
        return bill.entity_id, ap, ap_credit

    @classmethod
    async def settle_bill(
        cls,
        db: AsyncSession,
        bill_id: uuid.UUID,
        data: BillSettle,
        *,
        user_id: Optional[uuid.UUID] = None,
        entity_id: Optional[uuid.UUID] = None,
    ) -> BillSettlementResponse:
        """Settle a foreign supplier bill in full and post the difference.

        ``user_id`` is the authenticated actor: the settlement creates and
        posts a payment journal, so it passes the same approval gate
        (``ensure_approved``) as every other posting path. ``entity_id`` is
        the request's book scope: a bill stamped with another company is a
        404, and a settlement can never pay one company's bill from another
        company's bank account.
        """
        bill = await cls._load_bill(db, bill_id)

        if entity_id is not None and bill.entity_id != entity_id:
            raise BillSettlementError(
                f"No bill {bill_id} exists in this entity's book.",
                status_code=404,
                error_type="bill_not_found",
            )

        # Identity first (contract A.4 step 2), then the stored allocation:
        # a reversed or malformed journal reports what is wrong with it, not
        # a stale "already settled".
        entity_id, ap, ap_base = await cls._check_bill(db, bill)

        existing = (
            await db.execute(
                select(BillSettlement).where(
                    BillSettlement.bill_transaction_id == bill.id
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise BillSettlementError(
                f"Bill {bill_id} is already settled by payment "
                f"{existing.payment_transaction_id} on "
                f"{existing.settled_on.isoformat()}.",
                status_code=409,
                error_type="bill_already_settled",
            )

        # F64-3c-2 — a revaluation at a period end on/after this cash date
        # means the period's postings were not final; settling inside it
        # would double-count against the reversal.
        from src.models.bill_fx_revaluation import BillFxRevaluation

        revalued_rows = (
            await db.execute(
                select(BillFxRevaluation).where(
                    BillFxRevaluation.bill_transaction_id == bill.id,
                    BillFxRevaluation.period_end >= data.settled_on,
                )
            )
        ).scalars().all()
        periods = [
            row.period_end
            for row in revalued_rows
            if isinstance(row, BillFxRevaluation)
        ]
        if periods:
            # The first date no revaluation blocks is after the LATEST one;
            # naming an earlier period would suggest a date this same guard
            # still refuses.
            latest = max(periods)
            raise BillSettlementError(
                f"Bill {bill_id} was revalued at {latest.isoformat()}; "
                f"settling on {data.settled_on.isoformat()} would "
                "double-count against the revaluation reversal. Settle on or "
                f"after {(latest + timedelta(days=1)).isoformat()}.",
                status_code=409,
                error_type="fx_settlement_after_revaluation",
            )

        bank = await CoaService.get_account_by_code(
            db, data.bank_account_code.strip(), entity_id=entity_id
        )
        if bank is None or bank.category != "Asset" or bank.type != "Bank":
            raise BillSettlementError(
                f"bank account {data.bank_account_code!r} is not a Bank "
                "account in this entity's chart of accounts — add it or "
                "correct the code.",
                status_code=422,
                error_type="bill_bank_account_missing",
            )

        amount_base = int(data.amount_base)
        difference = ap_base - amount_base
        fx_account = None
        if difference > 0:
            fx_account = await CoaService.get_account_by_code(
                db, GAIN_CODE, entity_id=entity_id
            )
            if fx_account is None:
                raise BillSettlementError(
                    "the chart of accounts has no '4900 Exchange Gain "
                    "(realised)' account, so the realised gain cannot be "
                    "posted. Add it as a Revenue account and settle again.",
                    status_code=422,
                    error_type="bill_fx_account_missing",
                )
            if (fx_account.category, fx_account.type) != ("Revenue", "Revenue"):
                raise BillSettlementError(
                    f"account 4900 is {fx_account.category}/{fx_account.type}, "
                    "not Revenue/Revenue: a realised gain cannot be credited "
                    "there. Correct the account or add the right one.",
                    status_code=422,
                    error_type="bill_fx_account_missing",
                )
        elif difference < 0:
            fx_account = await CoaService.get_account_by_code(
                db, LOSS_CODE, entity_id=entity_id
            )
            if fx_account is None:
                raise BillSettlementError(
                    "the chart of accounts has no '5900 Exchange Loss "
                    "(realised)' account, so the realised loss cannot be "
                    "posted. Add it as an Expense account and settle again.",
                    status_code=422,
                    error_type="bill_fx_account_missing",
                )
            if (fx_account.category, fx_account.type) != ("Expense", "Expense"):
                raise BillSettlementError(
                    f"account 5900 is {fx_account.category}/{fx_account.type}, "
                    "not Expense/Expense: a realised loss cannot be debited "
                    "there. Correct the account or add the right one.",
                    status_code=422,
                    error_type="bill_fx_account_missing",
                )

        reference = bill.reference or str(bill.id)
        postings = [
            PostingCreate(
                account_id=ap.id,
                debit_amount=ap_base,
                description=f"Settlement of {reference} — Accounts Payable",
            ),
            PostingCreate(
                account_id=bank.id,
                credit_amount=amount_base,
                description=f"Settlement of {reference} — bank",
            ),
        ]
        if difference > 0 and fx_account is not None:
            postings.append(
                PostingCreate(
                    account_id=fx_account.id,
                    credit_amount=difference,
                    description=f"Settlement of {reference} — Exchange Gain",
                )
            )
        elif difference < 0 and fx_account is not None:
            postings.append(
                PostingCreate(
                    account_id=fx_account.id,
                    debit_amount=-difference,
                    description=f"Settlement of {reference} — Exchange Loss",
                )
            )

        base_currency = await cls._base_currency(db, bill)
        idempotency_key = uuid.uuid5(
            uuid.NAMESPACE_URL, f"bill-settlement:{bill.id}"
        )
        try:
            payment = await TransactionService.create_transaction(
                db,
                TransactionCreate(
                    description=f"Settlement of {reference}",
                    contact_id=bill.contact_id,
                    counterparty_required=bool(bill.counterparty_required),
                    currency=base_currency,
                    effective_date=data.settled_on,
                    postings=postings,
                    idempotency_key=idempotency_key,
                ),
                entity_id=entity_id,
                document_total=amount_base,
            )
        except IdempotencyConflictError as exc:
            # A previous attempt posted the payment but never wrote the
            # allocation. Reuse it ONLY if it encodes this same settlement.
            payment = (
                await db.execute(
                    select(Transaction)
                    .where(Transaction.id == exc.existing_transaction_id)
                    .options(selectinload(Transaction.postings))
                )
            ).scalar_one_or_none()
            if payment is None:
                raise
            bank_debit = sum(
                p.credit_amount
                for p in payment.postings
                if p.account_id == bank.id
            )
            if (
                payment.effective_date != data.settled_on
                or bank_debit != amount_base
            ):
                raise BillSettlementError(
                    f"Bill {bill_id} already has a settlement payment for "
                    f"{bank_debit} on {payment.effective_date}; this request "
                    f"asks for {amount_base} on {data.settled_on}. Reverse "
                    "the existing payment before recording a different one.",
                    status_code=409,
                    error_type="bill_settlement_conflict",
                ) from exc
        except IntegrityError:
            await db.rollback()
            payment = (
                await db.execute(
                    select(Transaction)
                    .where(Transaction.idempotency_key == idempotency_key)
                    .options(selectinload(Transaction.postings))
                )
            ).scalar_one_or_none()
            if payment is None:
                raise
        except TransactionServiceError as exc:
            raise BillSettlementError(
                exc.message,
                status_code=exc.status_code,
                error_type="bill_settlement_refused",
            ) from exc

        if payment.status == "draft":
            # The settlement payment is a ledger posting; the threshold gate
            # applies to it exactly as it does to any other entry. There is
            # no "it is only the cash side" exemption: a large payment out of
            # the bank is the kind of movement the gate exists to review.
            from src.services.orchestrator import (
                ApprovalRequiredError,
                CounterpartyRequiredError,
                DuplicateDocumentError,
                SystemActorRequiredError,
                ensure_approved,
            )

            try:
                await ensure_approved(db, payment.id, user_id)
            except ApprovalRequiredError as exc:
                raise BillSettlementError(
                    f"the settlement payment needs approval request "
                    f"{exc.approval_id} to be approved before it can post. "
                    f"The payment draft {payment.id} is stored; approve it "
                    "and settle again.",
                    status_code=409,
                    error_type="approval_required",
                ) from exc
            except SystemActorRequiredError as exc:
                raise BillSettlementError(
                    str(exc),
                    status_code=409,
                    error_type="system_actor_required",
                ) from exc
            except CounterpartyRequiredError as exc:
                raise BillSettlementError(
                    str(exc),
                    status_code=exc.status_code,
                    error_type="counterparty_required",
                ) from exc
            except DuplicateDocumentError as exc:
                raise BillSettlementError(
                    str(exc),
                    status_code=exc.status_code,
                    error_type="duplicate_document",
                ) from exc
            try:
                await TransactionService.post_transaction(
                    db, payment.id, entity_id=entity_id
                )
            except TransactionNotDraftError:
                payment = await db.get(Transaction, payment.id)

        settlement = BillSettlement(
            bill_transaction_id=bill.id,
            payment_transaction_id=payment.id,
            entity_id=entity_id,
            amount_base=amount_base,
            ap_base=ap_base,
            fx_difference=difference,
            settled_on=data.settled_on,
        )
        db.add(settlement)
        try:
            await db.commit()
        except IntegrityError:
            # Two callers raced the same bill: return what was stored.
            await db.rollback()
            existing = (
                await db.execute(
                    select(BillSettlement).where(
                        BillSettlement.bill_transaction_id == bill.id
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                return _to_response(existing)
            raise
        await db.refresh(settlement)
        return _to_response(settlement)

    @staticmethod
    async def get_settlement(
        db: AsyncSession,
        bill_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[BillSettlementResponse]:
        """The stored allocation for a bill, or None.

        ``entity_id`` is the request's book scope: an allocation stamped with
        another company reads as absent, not as a cross-book disclosure.
        """
        row = (
            await db.execute(
                select(BillSettlement).where(
                    BillSettlement.bill_transaction_id == bill_id
                )
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        if entity_id is not None and row.entity_id != entity_id:
            return None
        return _to_response(row)
