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
)
from src.services.coa_service import CoaService
from src.services.transaction_service import (
    IdempotencyConflictError,
    TransactionService,
)
from src.validators.migration import (
    MigrationBatchCreate,
    OpeningItemCreate,
)
from src.validators.transaction import PostingCreate, TransactionCreate

#: Longest description we hand to TransactionService; the full external id
#: stays on the opening item.
_DESCRIPTION_MAX = 160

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
            await OpeningItemService._require_contact(db, data.contact_id)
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
    ) -> None:
        """Refuse a contact id that does not exist before posting anything."""
        if contact_id is None:
            return
        contact = await db.get(Contact, contact_id)
        if contact is None:
            raise OpeningItemError(
                "contact_missing",
                f"contact {contact_id} does not exist",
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


__all__ = [
    "OpeningItemError",
    "OpeningItemService",
]
