"""Opening-item service — Mode A cutover (Contract F-MA-01).

Records one open sub-ledger fact and posts its two-leg clearing journal:

    ar_invoice       Dr 1100 AR control     Cr 3200 clearing
    ar_credit        Dr 3200 clearing       Cr 1100 AR control
    ap_bill          Dr 3200 clearing       Cr 2000 AP control
    ap_credit        Dr 2000 AP control     Cr 3200 clearing
    bank_withdrawal  Dr 3200 clearing       Cr bank account
    bank_deposit     Dr bank account        Cr 3200 clearing

Every amount is the base-currency gross.  No Revenue, Expense or VAT line is
ever posted: the source tax code and amount are metadata on the opening item,
never journal legs.  Batch atomicity and rollback are F-MA-03.
"""

from __future__ import annotations

import logging
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.models.account import Account
from src.models.contact import Contact
from src.models.migration import (
    AP_CONTROL_CODE,
    AR_AP_KINDS,
    AR_CONTROL_CODE,
    BANK_KINDS,
    VALID_OPENING_ITEM_KINDS,
    MigrationBatch,
    OpeningItem,
    OpeningItemSettlement,
)
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.services.coa_service import CoaService
from src.services.transaction_service import (
    IdempotencyConflictError,
    TransactionService,
    TransactionServiceError,
)
from src.validators.migration import (
    MigrationBatchCreate,
    OpeningItemCreate,
    OpeningItemSettleRequest,
    OpeningItemSettlementResult,
)
from src.validators.transaction import PostingCreate, TransactionCreate

#: Longest description we hand to TransactionService; the full external id
#: stays on the opening item.
_DESCRIPTION_MAX = 160

logger = logging.getLogger(__name__)

_RATE_SCALE_E8 = Decimal(100_000_000)


class OpeningItemError(Exception):
    """A typed refusal from the opening-item service.

    ``error_type`` is the stable name the API/chat can act on
    (``account_missing``, ``duplicate``, ``approval_required``, ...);
    ``transaction_id`` is present when a journal exists but may not post.
    """

    status_code: int = 422
    error_type: str = "opening_item_invalid"

    def __init__(
        self,
        error_type: str = "opening_item_invalid",
        message: Optional[str] = None,
        *,
        status_code: Optional[int] = None,
        transaction_id: Optional[uuid.UUID] = None,
    ) -> None:
        self.error_type = error_type
        self.message = message or error_type
        self.transaction_id = transaction_id
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)


def _rate_decimal(value: object) -> Decimal:
    """Parse a client-supplied rate into an exact Decimal, or refuse it."""
    try:
        rate = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise OpeningItemError(
            "exchange_rate_invalid",
            f"exchange rate {value!r} is not a decimal number",
        ) from None
    if not rate.is_finite():
        raise OpeningItemError(
            "exchange_rate_invalid",
            f"exchange rate {value!r} is not finite",
        )
    return rate


class OpeningItemService:
    """Stateless service for cutover batches and opening items."""

    # ------------------------------------------------------------------
    # Batch creation
    # ------------------------------------------------------------------

    @staticmethod
    async def create_batch(
        db: AsyncSession,
        data: MigrationBatchCreate,
    ) -> MigrationBatch:
        """Create a ``staged`` batch after validating its clearing account.

        Does not commit: the caller owns the transaction (and F-MA-03 owns
        the atomic batch commit).  A duplicate ``idempotency_key`` is a
        typed ``duplicate`` refusal, never a second batch.
        """
        existing = await db.execute(
            select(MigrationBatch).where(
                MigrationBatch.idempotency_key == data.idempotency_key
            )
        )
        if existing.scalar_one_or_none() is not None:
            raise OpeningItemError(
                "duplicate",
                f"migration batch idempotency key {data.idempotency_key} "
                "is already used",
                status_code=409,
            )

        clearing = await CoaService.get_account_by_code(
            db,
            data.clearing_account_code,
            entity_id=data.entity_id,
        )
        if clearing is None or not clearing.is_active:
            raise OpeningItemError(
                "account_missing",
                f"clearing account {data.clearing_account_code!r} is missing, "
                "inactive, or belongs to another entity",
            )
        if clearing.category != "Equity":
            raise OpeningItemError(
                "account_invalid",
                f"clearing account {data.clearing_account_code!r} is a "
                f"{clearing.category} account; it must be Equity",
            )

        batch = MigrationBatch(
            entity_id=data.entity_id,
            status="staged",
            source_platform=data.source_platform,
            cutover_date=data.cutover_date,
            currency=data.currency,
            tax_basis=str(data.tax_basis) if data.tax_basis is not None else None,
            manifest_hash=data.manifest_hash,
            freeze_proof_hash=data.freeze_proof_hash,
            clearing_account_id=clearing.id,
            idempotency_key=data.idempotency_key,
        )
        db.add(batch)
        await db.flush()
        return batch

    # ------------------------------------------------------------------
    # Posting rules (pure)
    # ------------------------------------------------------------------

    @staticmethod
    def postings_for(
        kind: str,
        amount_minor: int,
        *,
        ar_account_id: Optional[uuid.UUID] = None,
        ap_account_id: Optional[uuid.UUID] = None,
        clearing_account_id: Optional[uuid.UUID] = None,
        bank_account_id: Optional[uuid.UUID] = None,
    ) -> list[PostingCreate]:
        """Return the two balanced legs for one opening item.

        The caller resolves the account ids; this method is pure arithmetic
        and side selection.  Unused account arguments may stay ``None``.
        """
        kind_value = str(kind)
        if kind_value not in VALID_OPENING_ITEM_KINDS:
            raise OpeningItemError(
                "invalid_kind",
                f"unknown opening-item kind {kind_value!r}",
            )
        if amount_minor is None or amount_minor <= 0:
            raise OpeningItemError(
                "invalid_amount",
                "opening-item amount must be greater than zero",
            )

        amount = int(amount_minor)

        def leg(
            account_id: Optional[uuid.UUID],
            *,
            debit: int = 0,
            credit: int = 0,
            role: str,
        ) -> PostingCreate:
            if account_id is None:
                raise OpeningItemError(
                    "account_missing",
                    f"opening item {kind_value!r} needs a {role} account",
                )
            return PostingCreate(
                account_id=account_id,
                debit_amount=debit,
                credit_amount=credit,
            )

        if kind_value == "ar_invoice":
            return [
                leg(ar_account_id, debit=amount, role="AR control"),
                leg(clearing_account_id, credit=amount, role="clearing"),
            ]
        if kind_value == "ar_credit":
            return [
                leg(clearing_account_id, debit=amount, role="clearing"),
                leg(ar_account_id, credit=amount, role="AR control"),
            ]
        if kind_value == "ap_bill":
            return [
                leg(clearing_account_id, debit=amount, role="clearing"),
                leg(ap_account_id, credit=amount, role="AP control"),
            ]
        if kind_value == "ap_credit":
            return [
                leg(ap_account_id, debit=amount, role="AP control"),
                leg(clearing_account_id, credit=amount, role="clearing"),
            ]
        if kind_value == "bank_withdrawal":
            return [
                leg(clearing_account_id, debit=amount, role="clearing"),
                leg(bank_account_id, credit=amount, role="bank"),
            ]
        # bank_deposit
        return [
            leg(bank_account_id, debit=amount, role="bank"),
            leg(clearing_account_id, credit=amount, role="clearing"),
        ]

    @staticmethod
    def base_amount(
        amount_minor: int,
        currency: str,
        batch_currency: str,
        exchange_rate: Optional[object],
    ) -> tuple[int, Optional[int]]:
        """Translate a document gross into base minor units and its rate.

        Returns ``(base_amount_minor, exchange_rate_e8)``.  A same-currency
        item has no stored rate (``None``); a foreign one needs an explicit
        rate greater than zero.  The conversion uses ``Decimal`` with
        ``ROUND_HALF_UP`` — never binary floating point.
        """
        if amount_minor is None or amount_minor <= 0:
            raise OpeningItemError(
                "invalid_amount",
                "opening-item amount must be greater than zero",
            )

        document_currency = (currency or "").strip().upper()
        base_currency = (batch_currency or "").strip().upper()

        if document_currency == base_currency:
            if exchange_rate is None:
                return int(amount_minor), None
            rate = _rate_decimal(exchange_rate)
            if rate != Decimal(1):
                raise OpeningItemError(
                    "exchange_rate_invalid",
                    f"item currency {document_currency} is already the batch "
                    f"currency {base_currency}; its rate is 1, not "
                    f"{exchange_rate!r}",
                )
            return int(amount_minor), None

        if exchange_rate is None:
            raise OpeningItemError(
                "exchange_rate_required",
                f"item currency {document_currency} differs from the batch "
                f"currency {base_currency}: supply 'exchange_rate' (base "
                "minor units per document minor, e.g. 0.85 for £0.85/€)",
            )

        rate = _rate_decimal(exchange_rate)
        if rate <= 0:
            raise OpeningItemError(
                "exchange_rate_invalid",
                f"exchange rate {exchange_rate!r} must be greater than zero",
            )

        base_amount = (
            Decimal(int(amount_minor)) * rate
        ).quantize(Decimal(1), rounding=ROUND_HALF_UP)
        if base_amount <= 0:
            raise OpeningItemError(
                "exchange_rate_invalid",
                f"{amount_minor} {document_currency} at {exchange_rate!r} "
                "translates to zero base minor units — the amount is too "
                "small for the rate",
            )

        rate_e8 = int(rate * _RATE_SCALE_E8)
        return int(base_amount), rate_e8

    # ------------------------------------------------------------------
    # Settlement rules (pure)
    # ------------------------------------------------------------------

    @staticmethod
    def settlement_postings(
        kind: str,
        amount_minor: int,
        *,
        bank_account_id: Optional[uuid.UUID] = None,
        control_account_id: Optional[uuid.UUID] = None,
    ) -> list[PostingCreate]:
        """Return the two balanced cash legs for settling an opening item.

        The directions are the mirror of the item's opening journal:

            ar_invoice  (receipt)         Dr bank / Cr AR
            ar_credit   (refund paid)     Dr AR   / Cr bank
            ap_bill     (payment)         Dr AP   / Cr bank
            ap_credit   (refund received) Dr bank / Cr AP

        Bank opening items are deliberately refused: they are cleared by
        reconciliation against a statement, not by a settlement journal.
        The caller resolves the account ids; this method is pure side
        selection and arithmetic.
        """
        kind_value = str(kind)
        if kind_value in BANK_KINDS:
            raise OpeningItemError(
                "bank_item_not_settleable",
                "a bank opening item is cleared by reconciliation against "
                "the statement; it cannot be settled by a receipt or payment",
            )
        if kind_value not in AR_AP_KINDS:
            raise OpeningItemError(
                "invalid_kind",
                f"unknown opening-item kind {kind_value!r}",
            )
        if amount_minor is None or amount_minor <= 0:
            raise OpeningItemError(
                "invalid_amount",
                "settlement amount must be greater than zero",
            )
        if bank_account_id is None:
            raise OpeningItemError(
                "account_missing", "a settlement needs a bank account"
            )
        if control_account_id is None:
            raise OpeningItemError(
                "account_missing",
                f"opening item {kind_value!r} needs its control account",
            )

        amount = int(amount_minor)

        def bank_leg(*, debit: int = 0, credit: int = 0) -> PostingCreate:
            return PostingCreate(
                account_id=bank_account_id,
                debit_amount=debit,
                credit_amount=credit,
            )

        def control_leg(*, debit: int = 0, credit: int = 0) -> PostingCreate:
            return PostingCreate(
                account_id=control_account_id,
                debit_amount=debit,
                credit_amount=credit,
            )

        if kind_value == "ar_invoice":
            return [bank_leg(debit=amount), control_leg(credit=amount)]
        if kind_value == "ar_credit":
            return [control_leg(debit=amount), bank_leg(credit=amount)]
        if kind_value == "ap_bill":
            return [control_leg(debit=amount), bank_leg(credit=amount)]
        # ap_credit — a supplier refund received
        return [bank_leg(debit=amount), control_leg(credit=amount)]

    @staticmethod
    def validate_settlement_target(
        kind: str,
        item_status: str,
        batch_status: str,
    ) -> None:
        """Refuse an item that cannot be settled, before touching a journal.

        Pure string checks so the guard is testable without a database.
        The order is deliberate: a cutover that never committed has no
        settleable sub-ledger at all, then a bank item names the flow that
        owns it, and only then does the item's own lifecycle decide.
        """
        if batch_status != "posted":
            raise OpeningItemError(
                "batch_not_posted",
                f"the item's migration batch is {batch_status!r}; only a "
                "posted cutover has an open sub-ledger to settle",
                status_code=409,
            )
        if kind in BANK_KINDS:
            raise OpeningItemError(
                "bank_item_not_settleable",
                "a bank opening item is cleared by reconciliation against "
                "the statement; it cannot be settled by a receipt or payment",
            )
        if kind not in AR_AP_KINDS:
            raise OpeningItemError(
                "invalid_kind",
                f"unknown opening-item kind {kind!r}",
            )
        if item_status != "open":
            raise OpeningItemError(
                "item_not_open",
                f"the opening item is {item_status!r}; only an open item can "
                "be settled",
                status_code=409,
            )

    # ------------------------------------------------------------------
    # Item posting
    # ------------------------------------------------------------------

    @staticmethod
    async def post_item(
        db: AsyncSession,
        batch: MigrationBatch,
        data: OpeningItemCreate,
        user_id: Optional[uuid.UUID] = None,
        *,
        commit: bool = True,
        skip_approval: bool = False,
    ) -> OpeningItem:
        """Post one opening item's clearing journal and record the item.

        ``commit=False`` is the atomic-batch path (Contract F-MA-03): the
        journal is created and posted with a flush only, then the item is
        flushed and returned, so the batch service owns the single commit.
        ``skip_approval=True`` lets a batch approval stand in for the
        per-item threshold gate; both defaults preserve F-MA-01.
        """
        kind = OpeningItemService._validate_item(data, batch)

        # ---- Idempotent replay: the same fact under the same batch ----
        existing_item = await OpeningItemService._find_item(
            db, batch.entity_id, data.source_system, data.external_id
        )
        if existing_item is not None:
            if (
                existing_item.batch_id == batch.id
                and existing_item.kind == kind
            ):
                return existing_item
            raise OpeningItemError(
                "duplicate",
                f"opening item {data.external_id!r} from "
                f"{data.source_system!r} already exists for this entity "
                f"(kind {existing_item.kind!r}, batch "
                f"{existing_item.batch_id}); it is not this item",
                status_code=409,
            )

        # ---- Resolve the clearing and the kind's own accounts ----
        clearing = await OpeningItemService._load_clearing(db, batch)
        ar_account = ap_account = bank_account = None
        if data.contact_id is not None:
            await OpeningItemService._require_contact(
                db, data.contact_id, batch.entity_id
            )
        if kind in ("ar_invoice", "ar_credit"):
            ar_account = await OpeningItemService._require_account(
                db, AR_CONTROL_CODE, batch.entity_id
            )
            if ar_account.category != "Asset":
                raise OpeningItemError(
                    "account_invalid",
                    f"AR control {AR_CONTROL_CODE!r} is a "
                    f"{ar_account.category} account; it must be Asset",
                )
        elif kind in ("ap_bill", "ap_credit"):
            ap_account = await OpeningItemService._require_account(
                db, AP_CONTROL_CODE, batch.entity_id
            )
            if ap_account.category != "Liability":
                raise OpeningItemError(
                    "account_invalid",
                    f"AP control {AP_CONTROL_CODE!r} is a "
                    f"{ap_account.category} account; it must be Liability",
                )
        elif kind in BANK_KINDS:
            bank_account = await OpeningItemService._require_account(
                db, data.bank_account_code, batch.entity_id
            )

        # ---- Translate the document gross into base ----
        base_amount_minor, rate_e8 = OpeningItemService.base_amount(
            data.amount_minor,
            data.currency,
            batch.currency,
            data.exchange_rate,
        )

        postings = OpeningItemService.postings_for(
            kind,
            base_amount_minor,
            ar_account_id=ar_account.id if ar_account else None,
            ap_account_id=ap_account.id if ap_account else None,
            clearing_account_id=clearing.id,
            bank_account_id=bank_account.id if bank_account else None,
        )

        # ---- Build and post the journal ----
        description = f"MIG-{kind.upper()}-{data.external_id}"
        tx_data = TransactionCreate(
            description=description[:_DESCRIPTION_MAX],
            contact_id=data.contact_id,
            document_reference=data.document_reference,
            effective_date=data.issue_date,
            currency=batch.currency,
            postings=postings,
            idempotency_key=uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"{batch.id}:{kind}:{data.external_id}",
            ),
        )

        try:
            transaction = await TransactionService.create_transaction(
                db,
                tx_data,
                entity_id=batch.entity_id,
                commit=commit,
            )
        except IdempotencyConflictError as exc:
            return await OpeningItemService._resolve_idempotency_conflict(
                db,
                batch,
                data,
                kind,
                exc.existing_transaction_id,
            )

        # Trace the opening journal back to its cutover batch.  The column is
        # nullable for ordinary entries; post_transaction commits this stamp
        # together with the posting.
        transaction.migration_batch_id = batch.id

        # ---- Approval gate (leaves the draft in place on refusal) ----
        # A batch commit is one approved act (Contract F-MA-03): the batch's
        # named approval is the control, so it skips the per-item threshold.
        if not skip_approval:
            from src.services.orchestrator import (
                ApprovalRequiredError,
                ensure_approved,
            )

            try:
                await ensure_approved(db, transaction.id, user_id)
            except ApprovalRequiredError as exc:
                raise OpeningItemError(
                    "approval_required",
                    f"opening item {data.external_id!r} needs approval before "
                    f"it can post; the draft transaction {transaction.id} is "
                    "left in place",
                    status_code=409,
                    transaction_id=transaction.id,
                ) from exc

        transaction = await TransactionService.post_transaction(
            db,
            transaction.id,
            entity_id=batch.entity_id,
            commit=commit,
            # The batch path must not mirror a row it has not committed yet;
            # the batch service mirrors every journal after its single commit.
            mirror=commit,
        )

        tax_basis = OpeningItemService._resolved_tax_basis(data, batch, kind)

        item = OpeningItem(
            entity_id=batch.entity_id,
            batch_id=batch.id,
            kind=kind,
            source_system=data.source_system,
            external_id=data.external_id,
            contact_id=data.contact_id,
            document_reference=data.document_reference,
            issue_date=data.issue_date,
            due_date=data.due_date,
            currency=data.currency,
            exchange_rate_e8=rate_e8,
            amount_minor=data.amount_minor,
            base_amount_minor=base_amount_minor,
            outstanding_minor=base_amount_minor,
            tax_code=data.tax_code,
            tax_amount_minor=data.tax_amount_minor,
            tax_basis=tax_basis,
            bank_account_id=bank_account.id if bank_account else None,
            transaction_id=transaction.id,
            status="open",
        )
        db.add(item)
        if not commit:
            # Part of the caller's single transaction (Contract F-MA-03):
            # flush so the row and its generated id exist, but do not commit
            # or refresh. A duplicate surfaces at the batch's commit and
            # rolls the whole batch back.
            await db.flush()
            return item

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raced = await OpeningItemService._find_item(
                db, batch.entity_id, data.source_system, data.external_id
            )
            if raced is not None:
                if raced.batch_id == batch.id and raced.kind == kind:
                    return raced
                raise OpeningItemError(
                    "duplicate",
                    f"opening item {data.external_id!r} was recorded by "
                    "another request; it is not this item",
                    status_code=409,
                ) from None
            raise

        await db.refresh(item)
        return item

    # ------------------------------------------------------------------
    # Item settlement
    # ------------------------------------------------------------------

    @staticmethod
    async def settle_item(
        db: AsyncSession,
        item_id: uuid.UUID,
        data: OpeningItemSettleRequest,
        user_id: Optional[uuid.UUID],
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> OpeningItemSettlementResult:
        """Clear part or all of an opening AR/AP item with a real journal.

        The item row is locked for the whole operation.  The amount is base
        pence (``outstanding_minor`` is base), the control account comes from
        the item's own opening journal, and the cash leg is the requested
        active bank account in the same entity.  One commit writes the
        posted journal, the settlement row and the reduced outstanding
        balance; a retry with the same idempotency key returns the recorded
        settlement instead of posting or decrementing twice.

        ``entity_id`` is the request's book scope: another company's item
        answers the same typed 404 as a missing one, so a leaked id cannot
        settle it.
        """
        # ---- The actor is part of the control, not an optional label ----
        if user_id is None:
            raise OpeningItemError(
                "authentication_required",
                "settling an opening item posts a receipt or payment; an "
                "authenticated user is required and recorded on the "
                "settlement",
                status_code=401,
            )
        user = await db.get(User, user_id)
        if user is None or not getattr(user, "is_active", False):
            raise OpeningItemError(
                "authentication_required",
                "the user settling this opening item does not exist or is "
                "inactive; the settlement is not recorded anonymously",
                status_code=401,
            )

        # ---- Lock in the rollback path's order: batch, then item ----
        # A rollback locks the batch and then its items; taking the item
        # first here would let the two operations hold each other's next
        # lock. The plain read is only to learn the batch id, so the batch
        # can be locked before the item.
        row = (
            await db.execute(
                select(
                    OpeningItem.batch_id,
                    OpeningItem.entity_id,
                ).where(OpeningItem.id == item_id)
            )
        ).first()
        if row is None or (
            entity_id is not None and row.entity_id != entity_id
        ):
            # A foreign item is indistinguishable from a missing one: the
            # other company's book is not disclosed by a 403.
            raise OpeningItemError(
                "not_found",
                f"opening item {item_id} does not exist",
                status_code=404,
            )

        batch = (
            await db.execute(
                select(MigrationBatch)
                .where(MigrationBatch.id == row.batch_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if batch is None:
            raise OpeningItemError(
                "not_found",
                f"opening item {item_id} has no migration batch",
                status_code=404,
            )

        # ---- Lock the item for the whole settlement ----
        item = (
            await db.execute(
                select(OpeningItem)
                .where(OpeningItem.id == item_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if item is None or (
            entity_id is not None and item.entity_id != entity_id
        ):
            raise OpeningItemError(
                "not_found",
                f"opening item {item_id} does not exist",
                status_code=404,
            )

        # ---- Idempotent replay comes BEFORE the state guards ----
        # A replay arrives after the item is settled (or partially settled),
        # so it must return the recorded settlement rather than be refused
        # for no longer being open.
        replay = await OpeningItemService._replay_settlement(
            db, item.id, data
        )
        if replay is not None:
            return replay

        # ---- The batch must be a committed cutover ----
        OpeningItemService.validate_settlement_target(
            item.kind, item.status, batch.status
        )
        if data.settled_on < batch.cutover_date:
            raise OpeningItemError(
                "settlement_before_cutover",
                f"settlement date {data.settled_on} is before the cutover "
                f"date {batch.cutover_date}; an opening item cannot be "
                "settled before the position it belongs to",
            )

        # ---- The cash leg must be a real bank account in this entity ----
        bank = await db.get(Account, data.bank_account_id)
        if (
            bank is None
            or not bank.is_active
            or bank.entity_id != item.entity_id
        ):
            raise OpeningItemError(
                "bank_account_missing",
                f"bank account {data.bank_account_id} is missing, inactive, "
                "or belongs to another entity",
            )
        if (bank.category, bank.type) != ("Asset", "Bank"):
            raise OpeningItemError(
                "bank_account_invalid",
                f"account {bank.code!r} is {bank.category}/{bank.type}, not "
                "a Bank account; the cash leg must post to a bank account",
            )

        # ---- Never clear more than the item owes ----
        if data.amount_minor > item.outstanding_minor:
            raise OpeningItemError(
                "amount_exceeds_outstanding",
                f"settlement of {data.amount_minor} exceeds the item's "
                f"outstanding {item.outstanding_minor} base pence",
            )

        # ---- The control account is the item's own, not a guess ----
        control = await OpeningItemService._settlement_control_account(
            db, item, batch
        )
        postings = OpeningItemService.settlement_postings(
            item.kind,
            data.amount_minor,
            bank_account_id=bank.id,
            control_account_id=control.id,
        )

        reference = (
            data.reference
            if data.reference is not None
            else item.document_reference
        )
        description = f"SETTLE-{item.kind.upper()}-{item.external_id}"
        tx_data = TransactionCreate(
            description=description[:_DESCRIPTION_MAX],
            contact_id=item.contact_id,
            document_reference=reference,
            effective_date=data.settled_on,
            currency=batch.currency,
            postings=postings,
            idempotency_key=data.idempotency_key,
        )

        try:
            transaction = await TransactionService.create_transaction(
                db,
                tx_data,
                entity_id=item.entity_id,
                # The amount is already base pence: no translation applies.
                commit=False,
                document_total=data.amount_minor,
            )
        except IdempotencyConflictError as exc:
            # Another request with this key won the race (or a previous
            # attempt committed). Return its settlement only if it encodes
            # this exact request; anything else is a conflict. If the
            # winner's transaction is not visible yet, refuse with a retry
            # rather than returning None from a non-optional result.
            replay = await OpeningItemService._replay_settlement(
                db,
                item.id,
                data,
                transaction_id=exc.existing_transaction_id,
            )
            if replay is not None:
                return replay
            raise OpeningItemError(
                "idempotency_conflict",
                "another settlement using this idempotency key is still "
                "committing; retry with the same key",
                status_code=409,
            )
        except IntegrityError:
            # The unique idempotency index fired between the pre-check and
            # the insert: the session is unusable until rolled back, then the
            # winner's settlement answers this request if it is the same one.
            await db.rollback()
            replay = await OpeningItemService._replay_settlement(
                db, item_id, data
            )
            if replay is not None:
                return replay
            raise OpeningItemError(
                "idempotency_conflict",
                "another settlement using this idempotency key was recorded "
                "concurrently; retry with a fresh key",
                status_code=409,
            ) from None
        except TransactionServiceError as exc:
            # Nothing this attempt wrote may survive a refused journal.
            await db.rollback()
            raise OpeningItemError(
                exc.error_type or "settlement_refused",
                f"the settlement journal was refused: {exc.message}",
                status_code=exc.status_code,
            ) from exc

        # Stamp the settlement's journal with the cutover batch. The verify
        # service proves AR/AP parity from the batch's own posted journals;
        # without the stamp a settlement would reduce the open items while
        # leaving the batch control balance untouched, and the cutover would
        # stop proving itself after the first receipt.
        transaction.migration_batch_id = item.batch_id

        try:
            transaction = await TransactionService.post_transaction(
                db,
                transaction.id,
                entity_id=item.entity_id,
                commit=False,
                mirror=False,
            )
        except TransactionServiceError as exc:
            await db.rollback()
            raise OpeningItemError(
                exc.error_type or "settlement_refused",
                f"the settlement journal was refused: {exc.message}",
                status_code=exc.status_code,
            ) from exc

        settlement = OpeningItemSettlement(
            entity_id=item.entity_id,
            opening_item_id=item.id,
            transaction_id=transaction.id,
            amount_minor=data.amount_minor,
            settled_on=data.settled_on,
            created_by=user_id,
        )
        db.add(settlement)

        remaining = item.outstanding_minor - data.amount_minor
        item.outstanding_minor = remaining
        if remaining == 0:
            item.status = "settled"
        # A partial settlement leaves the item open with the reduced balance;
        # the ageing report is the same open item, smaller.

        try:
            await db.commit()
        except IntegrityError:
            # Two callers raced one idempotency key. The loser owns no
            # journal: roll its attempt back and return the winner's
            # settlement if it is this request.
            await db.rollback()
            replay = await OpeningItemService._replay_settlement(
                db, item_id, data
            )
            if replay is not None:
                return replay
            raise OpeningItemError(
                "idempotency_conflict",
                "another settlement using this idempotency key was recorded "
                "concurrently; retry with a fresh key",
                status_code=409,
            ) from None

        # The journal is committed, so a mirror outage must never fail the
        # settlement: the ledger is the book and the mirror outbox records
        # what could not be delivered. Mirror in the same style the batch
        # commit uses, after the atomic DB unit rather than inside it.
        try:
            from src.services.migration_batch_service import (
                MigrationBatchService,
            )

            await MigrationBatchService._mirror_transactions(
                db, [transaction.id], item.entity_id
            )
        except Exception:  # noqa: BLE001 — mirroring is best effort
            logger.exception(
                "Could not mirror opening-item settlement transaction %s",
                transaction.id,
            )

        await db.refresh(settlement)
        await db.refresh(item)
        return OpeningItemService._settlement_result(settlement, item)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_item(
        data: OpeningItemCreate,
        batch: MigrationBatch,
    ) -> str:
        """Validate the batch-dependent rules and return the kind string."""
        kind = str(data.kind)
        if kind not in VALID_OPENING_ITEM_KINDS:
            raise OpeningItemError(
                "invalid_kind",
                f"unknown opening-item kind {kind!r}",
            )

        if data.entity_id is not None and data.entity_id != batch.entity_id:
            raise OpeningItemError(
                "entity_mismatch",
                f"opening item entity {data.entity_id} does not match batch "
                f"entity {batch.entity_id}",
            )

        if not (data.source_system or "").strip():
            raise OpeningItemError(
                "invalid_input",
                "opening item source_system must not be blank",
            )
        if not (data.external_id or "").strip():
            raise OpeningItemError(
                "invalid_input",
                "opening item external_id must not be blank",
            )
        if data.amount_minor is None or data.amount_minor <= 0:
            raise OpeningItemError(
                "invalid_amount",
                "opening-item amount must be greater than zero",
            )
        if data.tax_amount_minor is not None and data.tax_amount_minor < 0:
            raise OpeningItemError(
                "invalid_amount",
                "opening-item tax amount must not be negative",
            )
        currency = (data.currency or "").strip()
        if len(currency) != 3 or not currency.isalpha():
            raise OpeningItemError(
                "invalid_currency",
                "opening item currency must be a three-letter ISO 4217 code",
            )

        if kind in AR_AP_KINDS:
            if data.contact_id is None:
                raise OpeningItemError(
                    "contact_required",
                    "AR/AP opening items require a contact",
                )
            if not (data.document_reference or "").strip():
                raise OpeningItemError(
                    "document_reference_required",
                    "AR/AP opening items require a document reference",
                )
            if data.due_date is None:
                raise OpeningItemError(
                    "due_date_required",
                    "AR/AP opening items require a due date",
                )
            if not (data.tax_code or "").strip():
                raise OpeningItemError(
                    "tax_code_required",
                    "AR/AP opening items require a tax code",
                )
            if data.tax_amount_minor is None:
                raise OpeningItemError(
                    "tax_amount_required",
                    "AR/AP opening items require a tax amount (0 allowed)",
                )
            if data.tax_basis is None and batch.tax_basis is None:
                raise OpeningItemError(
                    "tax_basis_required",
                    "AR/AP opening items require a tax basis (or one on the "
                    "batch)",
                )
        elif kind in BANK_KINDS:
            if not (data.bank_account_code or "").strip():
                raise OpeningItemError(
                    "bank_account_required",
                    "bank opening items require a bank account code",
                )

        return kind

    @staticmethod
    def _resolved_tax_basis(
        data: OpeningItemCreate,
        batch: MigrationBatch,
        kind: str,
    ) -> Optional[str]:
        """AR/AP inherit the batch's basis; bank items keep their own."""
        if kind in AR_AP_KINDS:
            basis = data.tax_basis if data.tax_basis is not None else batch.tax_basis
            return str(basis) if basis is not None else None
        return str(data.tax_basis) if data.tax_basis is not None else None

    @staticmethod
    async def _require_contact(
        db: AsyncSession,
        contact_id: Optional[uuid.UUID],
        entity_id: uuid.UUID,
    ) -> None:
        """Refuse a contact that is missing or belongs to another book."""
        if contact_id is None:
            return
        contact = await db.get(Contact, contact_id)
        if contact is None:
            raise OpeningItemError(
                "contact_missing",
                f"contact {contact_id} does not exist",
            )
        if contact.entity_id != entity_id:
            raise OpeningItemError(
                "contact_entity_mismatch",
                f"contact {contact_id} belongs to another entity; the "
                "opening item must use a contact in the batch's book",
            )

    @staticmethod
    async def _require_account(
        db: AsyncSession,
        code: Optional[str],
        entity_id: uuid.UUID,
    ):
        """Resolve one COA account by code and entity, refusing unusable ones."""
        if not code:
            raise OpeningItemError(
                "account_missing",
                "an account code is required",
            )
        account = await CoaService.get_account_by_code(
            db, code, entity_id=entity_id
        )
        if account is None or not account.is_active:
            raise OpeningItemError(
                "account_missing",
                f"account {code!r} is missing, inactive, or belongs to "
                "another entity",
            )
        return account

    @staticmethod
    async def _load_clearing(db: AsyncSession, batch: MigrationBatch):
        """Load the batch's clearing account and prove it is Equity."""
        clearing_row = await db.get(Account, batch.clearing_account_id)
        if clearing_row is None:
            raise OpeningItemError(
                "account_missing",
                f"batch clearing account {batch.clearing_account_id} is "
                "missing",
            )
        clearing = await OpeningItemService._require_account(
            db, clearing_row.code, batch.entity_id
        )
        if clearing.category != "Equity":
            raise OpeningItemError(
                "account_invalid",
                f"clearing account {clearing.code!r} is a "
                f"{clearing.category} account; it must be Equity",
            )
        return clearing

    @staticmethod
    async def _find_item(
        db: AsyncSession,
        entity_id: uuid.UUID,
        source_system: str,
        external_id: str,
    ) -> Optional[OpeningItem]:
        """Find the active item this (entity, source, external id) names.

        A voided item no longer owns its source key: a rollback voids the
        batch's items, so a later cutover may carry the same document again.
        The partial unique index enforces the same rule in the database.
        """
        result = await db.execute(
            select(OpeningItem).where(
                OpeningItem.entity_id == entity_id,
                OpeningItem.source_system == source_system,
                OpeningItem.external_id == external_id,
                OpeningItem.status != "void",
            )
        )
        return result.scalars().first()

    @staticmethod
    async def _resolve_idempotency_conflict(
        db: AsyncSession,
        batch: MigrationBatch,
        data: OpeningItemCreate,
        kind: str,
        existing_transaction_id: uuid.UUID,
    ) -> OpeningItem:
        """Return the item behind a retried journal, or refuse the collision."""
        result = await db.execute(
            select(OpeningItem).where(
                OpeningItem.transaction_id == existing_transaction_id
            )
        )
        existing_item = result.scalars().first()
        if (
            existing_item is not None
            and existing_item.batch_id == batch.id
            and existing_item.kind == kind
            and existing_item.external_id == data.external_id
            and existing_item.source_system == data.source_system
        ):
            return existing_item
        raise OpeningItemError(
            "duplicate",
            f"the journal idempotency key for {data.external_id!r} is "
            f"already used by transaction {existing_transaction_id}; it "
            "does not belong to this opening item",
            status_code=409,
            transaction_id=existing_transaction_id,
        )

    # ------------------------------------------------------------------
    # Settlement helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _settlement_control_account(
        db: AsyncSession,
        item: OpeningItem,
        batch: MigrationBatch,
    ) -> Account:
        """The control account named by the item's own opening journal.

        The opening journal has exactly two legs: the batch's clearing
        account and the item's AR/AP control. Reading the non-clearing leg
        means a non-standard control account (a tenant's own 1100) settles
        correctly instead of being forced onto the default code.

        Only a *missing* journal (``transaction_id IS NULL``) falls back to
        1100/2000. A journal that exists but carries no unique non-clearing
        leg is malformed; guessing a control there would post a journal that
        does not pair with the item's history.
        """
        if item.transaction_id is None:
            code = (
                AR_CONTROL_CODE
                if item.kind in ("ar_invoice", "ar_credit")
                else AP_CONTROL_CODE
            )
            return await OpeningItemService._require_account(
                db, code, item.entity_id
            )

        postings = list(
            (
                await db.execute(
                    select(Posting).where(
                        Posting.transaction_id == item.transaction_id
                    )
                )
            ).scalars().all()
        )
        control_ids = {
            posting.account_id
            for posting in postings
            if posting.account_id != batch.clearing_account_id
        }
        if len(control_ids) != 1:
            raise OpeningItemError(
                "opening_item_malformed",
                f"opening item {item.id} has {len(control_ids)} non-clearing "
                "accounts in its opening journal; exactly one control "
                "account is required to settle it",
            )
        control = await db.get(Account, next(iter(control_ids)))
        if (
            control is None
            or not control.is_active
            or control.entity_id != item.entity_id
        ):
            raise OpeningItemError(
                "account_missing",
                f"the control account behind opening item {item.id} is "
                "missing, inactive, or belongs to another entity",
            )
        return control

    @staticmethod
    async def _replay_settlement(
        db: AsyncSession,
        item_id: uuid.UUID,
        data: OpeningItemSettleRequest,
        *,
        transaction_id: Optional[uuid.UUID] = None,
    ) -> Optional[OpeningItemSettlementResult]:
        """Return the settlement this key already recorded, or ``None``.

        A key that is already used by a journal which is not this settlement
        — or by a settlement whose item, amount, date, reference or bank leg
        differs from the request — is a typed conflict. A replay must never
        post or decrement a second time.
        """
        if transaction_id is not None:
            transaction = await db.get(Transaction, transaction_id)
        else:
            transaction = (
                await db.execute(
                    select(Transaction).where(
                        Transaction.idempotency_key == data.idempotency_key
                    )
                )
            ).scalar_one_or_none()
        if transaction is None:
            return None

        settlement = (
            await db.execute(
                select(OpeningItemSettlement).where(
                    OpeningItemSettlement.transaction_id == transaction.id
                )
            )
        ).scalar_one_or_none()
        if settlement is None:
            raise OpeningItemError(
                "idempotency_conflict",
                f"idempotency key {data.idempotency_key} is already used by "
                f"transaction {transaction.id}, which is not an opening-item "
                "settlement; supply a fresh key",
                status_code=409,
            )

        item = await db.get(OpeningItem, item_id)
        expected_reference = (
            data.reference
            if data.reference is not None
            else (item.document_reference if item is not None else None)
        )
        matches = bool(
            item is not None
            and settlement.opening_item_id == item_id
            and settlement.entity_id == item.entity_id
            and settlement.amount_minor == data.amount_minor
            and settlement.settled_on == data.settled_on
            and transaction.status == "posted"
            and transaction.document_reference == expected_reference
        )

        if matches and item is not None:
            postings = list(
                (
                    await db.execute(
                        select(Posting).where(
                            Posting.transaction_id == transaction.id
                        )
                    )
                ).scalars().all()
            )
            amount = data.amount_minor
            if item.kind in ("ar_invoice", "ap_credit"):
                # Money in: the bank is debited.
                bank_leg = any(
                    posting.account_id == data.bank_account_id
                    and posting.debit_amount == amount
                    and posting.credit_amount == 0
                    for posting in postings
                )
            else:
                # Money out: the bank is credited.
                bank_leg = any(
                    posting.account_id == data.bank_account_id
                    and posting.credit_amount == amount
                    and posting.debit_amount == 0
                    for posting in postings
                )
            matches = bank_leg

        if not matches or item is None:
            raise OpeningItemError(
                "idempotency_conflict",
                f"idempotency key {data.idempotency_key} already settled "
                "this opening item with a different payload (item, amount, "
                "date, reference or bank account); supply a fresh key for a "
                "different settlement",
                status_code=409,
            )
        return OpeningItemService._settlement_result(settlement, item)

    @staticmethod
    def _settlement_result(
        settlement: OpeningItemSettlement,
        item: OpeningItem,
    ) -> OpeningItemSettlementResult:
        """Map the stored settlement and the item's current position."""
        return OpeningItemSettlementResult(
            id=settlement.id,
            entity_id=settlement.entity_id,
            opening_item_id=settlement.opening_item_id,
            transaction_id=settlement.transaction_id,
            amount_minor=settlement.amount_minor,
            settled_on=settlement.settled_on,
            outstanding_minor=item.outstanding_minor,
            status=item.status,
            created_by=settlement.created_by,
            created_at=settlement.created_at,
        )


__all__ = [
    "OpeningItemError",
    "OpeningItemService",
]
