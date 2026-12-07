"""Atomic Mode A batch commit and rollback — Contract F-MA-03.

One cutover is one database transaction: the opening trial balance, every
opening item's clearing journal and every future-dated schedule journal are
created and posted with ``commit=False``, the clearing account is deactivated
as the lock, and exactly one ``db.commit()`` makes the whole batch visible.
Any failure rolls everything back and marks the batch ``failed``; a caller can
retry the same payload because every journal carries a deterministic
idempotency key.

Rollback is the mirror image in one transaction: every batch-stamped posted
transaction is reversed with the batch id stamped on the reversing row (the
batch-scoped verify must net original and reversal), the opening items are
voided, the clearing account is reactivated, and one commit makes it so.

Mirroring to Formance is deliberately outside the atomic unit: it runs after
the commit, best-effort, and never un-posts a committed batch.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.contact import Contact
from src.models.migration import (
    AP_CONTROL_CODE,
    AR_AP_KINDS,
    AR_CONTROL_CODE,
    BANK_KINDS,
    MigrationBatch,
    OpeningItem,
)
from src.models.transaction import Transaction
from src.services.coa_service import CoaService
from src.services.entity_service import get_ledger_for_entity
from src.services.migration_verify_service import MigrationVerifyService
from src.services.opening_item_service import OpeningItemError, OpeningItemService
from src.services.transaction_service import TransactionService
from src.validators.migration import (
    ApprovalInput,
    CutoverPostingInput,
    MigrationCommitRequest,
    MigrationCommitResult,
    MigrationRollbackRequest,
    MigrationValidateRequest,
)
from src.validators.transaction import PostingCreate, TransactionCreate

logger = logging.getLogger(__name__)

#: The control accounts the opening TB must never post to directly: the open
#: sub-ledger items are what carry them, through the clearing account.
_TB_FORBIDDEN_CODES = (AR_CONTROL_CODE, AP_CONTROL_CODE)

_HEX64 = re.compile(r"^[0-9a-f]{64}$")

#: Batch lifecycle states a commit may start from. ``failed`` is a retry.
_COMMITTABLE_STATUSES = ("staged", "failed")


class MigrationBatchError(Exception):
    """A typed refusal from the batch commit/rollback service.

    ``error_type`` is the stable name the API and chat can act on
    (``approval_required``, ``tb_control_account_forbidden``,
    ``invalid_state``, ``commit_failed``, ...).
    """

    status_code: int = 422
    error_type: str = "migration_batch_invalid"

    def __init__(
        self,
        error_type: str = "migration_batch_invalid",
        message: Optional[str] = None,
        *,
        status_code: Optional[int] = None,
    ) -> None:
        self.error_type = error_type
        self.message = message or error_type
        if status_code is not None:
            self.status_code = status_code
        super().__init__(self.message)


def _transaction_key(batch_id: uuid.UUID, label: str) -> uuid.UUID:
    """Deterministic journal idempotency key for one batch part.

    A retried commit reuses the same keys, so it either finds nothing (the
    failed attempt rolled back) or refuses to create a duplicate — it can
    never post the same part twice.
    """
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{batch_id}:{label}")


def _require_hex64(value: Optional[str], field_name: str) -> str:
    """Refuse an approval/freeze hash that is not 64 lowercase hex."""
    cleaned = (value or "").strip()
    if not _HEX64.fullmatch(cleaned):
        raise MigrationBatchError(
            "invalid_hash",
            f"{field_name} must be 64 lowercase hexadecimal characters",
        )
    return cleaned


def _validate_approval(approval: Optional[ApprovalInput]) -> ApprovalInput:
    """Require a named, scoped, hash-backed approval."""
    if approval is None:
        raise MigrationBatchError(
            "approval_required",
            "the cutover needs a named approval (name, scope and hash)",
        )
    if not (approval.name or "").strip():
        raise MigrationBatchError(
            "approval_required", "the approval must name who approved it"
        )
    if not (approval.scope or "").strip():
        raise MigrationBatchError(
            "approval_required", "the approval must state what it covered"
        )
    _require_hex64(approval.hash, "approval hash")
    return approval


def _approved_at(approval: ApprovalInput) -> datetime:
    """The approval time as an aware UTC timestamp."""
    at = approval.at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        return at.replace(tzinfo=timezone.utc)
    return at


class MigrationBatchService:
    """Stateless service for one cutover batch's commit and rollback."""

    # ------------------------------------------------------------------
    # Read / dry run (F-MA-04)
    # ------------------------------------------------------------------

    @staticmethod
    async def get_batch(
        db: AsyncSession, batch_id: uuid.UUID
    ) -> MigrationBatch:
        """Load one batch, or refuse it with the service's typed 404."""
        batch = await db.get(MigrationBatch, batch_id)
        if batch is None:
            raise MigrationBatchError(
                "not_found",
                f"migration batch {batch_id} does not exist",
                status_code=404,
            )
        return batch

    @staticmethod
    async def validate_payload(
        db: AsyncSession,
        batch: MigrationBatch,
        data: MigrationValidateRequest,
    ) -> dict[str, Any]:
        """Run a commit's financial checks without posting or approving.

        This is the safety net under the migration skill's local gates: an
        unbalanced TB, a control-account line, a wrong cutover date, an
        unusable account, an opening-item rule or a schedule date is reported
        as ``valid: false`` with every error collected. Approval and freeze
        proof are deliberately not required, and nothing is written.
        """
        errors: list[str] = []
        opening_tb = data.opening_tb

        # The TB's arithmetic (the validate schema is lenient on purpose).
        total_debits = sum(p.debit_amount for p in opening_tb.postings)
        total_credits = sum(p.credit_amount for p in opening_tb.postings)
        if total_debits != total_credits:
            errors.append(
                f"opening TB is unbalanced: debits {total_debits} != "
                f"credits {total_credits}"
            )
        if total_debits == 0:
            errors.append(
                "opening TB must carry at least one positive amount"
            )

        # The opening items carry AR/AP, never the TB.
        for posting in opening_tb.postings:
            if posting.account_code in _TB_FORBIDDEN_CODES:
                errors.append(
                    f"opening TB must not post to control account "
                    f"{posting.account_code!r}; the opening items carry "
                    "AR/AP through the clearing account"
                )

        if opening_tb.effective_date != batch.cutover_date:
            errors.append(
                f"opening TB effective date {opening_tb.effective_date} "
                f"must equal the batch cutover date {batch.cutover_date}"
            )

        # Resolve each code the same way the commit preflight does.
        resolved: dict[str, Account | None] = {}

        async def resolve_code(code: str, where: str) -> Account | None:
            if code not in resolved:
                resolved[code] = await CoaService.get_account_by_code(
                    db, code, entity_id=batch.entity_id
                )
            account = resolved[code]
            if account is None or not account.is_active:
                errors.append(
                    f"{where} account {code!r} is missing, inactive, or "
                    "belongs to another entity"
                )
            return account

        for posting in opening_tb.postings:
            await resolve_code(posting.account_code, "opening TB")

        for index, schedule in enumerate(data.schedules):
            label = schedule.description or f"schedule {index}"
            debits = sum(p.debit_amount for p in schedule.postings)
            credits = sum(p.credit_amount for p in schedule.postings)
            if debits != credits:
                errors.append(
                    f"schedule {label!r} is unbalanced: debits {debits} != "
                    f"credits {credits}"
                )
            if debits == 0:
                errors.append(
                    f"schedule {label!r} must carry at least one positive "
                    "amount"
                )
            if schedule.effective_date <= batch.cutover_date:
                errors.append(
                    f"schedule {label!r} is dated {schedule.effective_date}; "
                    "every schedule journal must be after the cutover date "
                    f"{batch.cutover_date}"
                )
            for posting in schedule.postings:
                await resolve_code(
                    posting.account_code, f"schedule {label!r}"
                )

        # The clearing account is the batch's lock target.
        clearing = await db.get(Account, batch.clearing_account_id)
        if clearing is None or not clearing.is_active:
            errors.append(
                f"batch clearing account {batch.clearing_account_id} is "
                "missing or inactive; it must be active when the batch starts"
            )
        elif clearing.category != "Equity":
            errors.append(
                f"batch clearing account {clearing.code!r} is a "
                f"{clearing.category} account; it must be Equity"
            )

        # Opening items: structural rules, contacts and their own accounts.
        seen_items: set[tuple[str, str]] = set()
        for item in data.opening_items:
            item_key = (item.source_system, item.external_id)
            if item_key in seen_items:
                errors.append(
                    f"opening item {item.external_id!r} from "
                    f"{item.source_system!r} appears more than once"
                )
            seen_items.add(item_key)

            if item.issue_date > batch.cutover_date:
                errors.append(
                    f"opening item {item.external_id!r} is dated "
                    f"{item.issue_date}, after the cutover date "
                    f"{batch.cutover_date}"
                )

            try:
                kind = OpeningItemService._validate_item(item, batch)
            except OpeningItemError as exc:
                errors.append(
                    f"opening item {item.external_id!r}: {exc.message}"
                )
                continue

            # The same translation the posting path performs: a foreign item
            # without a rate (or with an impossible one) is refused here, not
            # halfway through a commit.
            try:
                OpeningItemService.base_amount(
                    item.amount_minor,
                    item.currency,
                    batch.currency,
                    item.exchange_rate,
                )
            except OpeningItemError as exc:
                errors.append(
                    f"opening item {item.external_id!r}: {exc.message}"
                )
                continue

            if (
                item.contact_id is not None
                and await db.get(Contact, item.contact_id) is None
            ):
                errors.append(
                    f"opening item {item.external_id!r}: contact "
                    f"{item.contact_id} does not exist"
                )

            if kind in AR_AP_KINDS:
                code = (
                    AR_CONTROL_CODE
                    if kind in ("ar_invoice", "ar_credit")
                    else AP_CONTROL_CODE
                )
                account = await resolve_code(
                    code, f"opening item {item.external_id!r}"
                )
                expected_category = (
                    "Asset" if code == AR_CONTROL_CODE else "Liability"
                )
                if (
                    account is not None
                    and account.category != expected_category
                ):
                    errors.append(
                        f"opening item {item.external_id!r}: control account "
                        f"{code!r} is a {account.category} account; it must "
                        f"be {expected_category}"
                    )
            elif kind in BANK_KINDS and item.bank_account_code:
                await resolve_code(
                    item.bank_account_code,
                    f"opening item {item.external_id!r}",
                )

        return {
            "valid": not errors,
            "errors": errors,
            "counts": MigrationBatchService._counts(data),
        }

    # ------------------------------------------------------------------
    # Commit
    # ------------------------------------------------------------------

    @staticmethod
    async def commit_batch(
        db: AsyncSession,
        batch_id: uuid.UUID,
        data: MigrationCommitRequest,
        user_id: Optional[uuid.UUID] = None,
    ) -> MigrationCommitResult:
        """Commit the whole cutover in exactly one database transaction.

        A ``posted`` batch returns its existing result without posting again;
        a ``reversed`` batch is refused; ``staged`` and ``failed`` batches may
        be committed (a retry is safe because every journal key is derived
        from the batch id).

        Structural validation that needs the batch row — approval, freeze
        proof, dates, the TB control-account ban and account resolution for
        the TB — happens before anything is written, so a refusal leaves the
        batch ``staged`` with no ledger rows.
        """
        batch = await MigrationBatchService._load_for_update(db, batch_id)
        if batch is None:
            raise MigrationBatchError(
                "not_found",
                f"migration batch {batch_id} does not exist",
                status_code=404,
            )
        if batch.status == "posted":
            return await MigrationBatchService._result(
                db, batch, statement_balances=data.statement_balances
            )
        if batch.status == "reversed":
            raise MigrationBatchError(
                "already_reversed",
                f"migration batch {batch_id} has been reversed; post a new "
                "batch instead of re-committing it",
                status_code=409,
            )
        if batch.status not in _COMMITTABLE_STATUSES:
            raise MigrationBatchError(
                "invalid_state",
                f"migration batch {batch_id} has status {batch.status!r}; "
                "only a staged or failed batch can be committed",
                status_code=409,
            )

        approval = _validate_approval(data.approval)
        await MigrationBatchService._preflight(db, batch, data)

        try:
            await MigrationBatchService._post_opening_tb(
                db, batch, data
            )
            for item_data in data.opening_items:
                await OpeningItemService.post_item(
                    db,
                    batch,
                    item_data,
                    user_id,
                    commit=False,
                    skip_approval=True,
                )
            for index, schedule in enumerate(data.schedules):
                await MigrationBatchService._post_schedule(
                    db, batch, schedule, index
                )

            counts = MigrationBatchService._counts(data)
            batch.status = "posted"
            batch.approval_name = approval.name
            batch.approval_at = _approved_at(approval)
            batch.approval_scope = approval.scope
            batch.approval_hash = approval.hash
            batch.freeze_proof_hash = (data.freeze_proof_hash or "").strip()
            batch.posted_at = datetime.now(timezone.utc)
            batch.counts = counts

            # The clearing lock: an inactive account is refused by
            # TransactionService._validate_accounts, so this is a real gate,
            # not a UI flag.
            clearing = await db.get(Account, batch.clearing_account_id)
            if clearing is None:
                raise MigrationBatchError(
                    "clearing_account_unavailable",
                    f"batch clearing account {batch.clearing_account_id} is "
                    "missing",
                )
            clearing.is_active = False

            # ---- The one and only commit on the success path ----
            await db.commit()
        except Exception as exc:
            await MigrationBatchService._abort_commit(db, batch_id, exc)
            raise MigrationBatchService._as_batch_error(
                batch_id, exc
            ) from exc

        # After the single commit the batch is posted; a mirror or verify
        # failure must never turn it into a failure.
        await MigrationBatchService._mirror_batch(db, batch)
        return await MigrationBatchService._result(
            db, batch, statement_balances=data.statement_balances
        )

    @staticmethod
    async def _preflight(
        db: AsyncSession,
        batch: MigrationBatch,
        data: MigrationCommitRequest,
    ) -> None:
        """Refuse an unrunnable cutover before writing anything."""
        _require_hex64(data.freeze_proof_hash, "freeze_proof_hash")

        opening_tb = data.opening_tb
        if opening_tb.effective_date != batch.cutover_date:
            raise MigrationBatchError(
                "cutover_date_mismatch",
                f"opening TB effective date {opening_tb.effective_date} must "
                f"equal the batch cutover date {batch.cutover_date}",
            )

        for posting in opening_tb.postings:
            if posting.account_code in _TB_FORBIDDEN_CODES:
                raise MigrationBatchError(
                    "tb_control_account_forbidden",
                    f"opening TB must not post to control account "
                    f"{posting.account_code!r}; the opening items carry "
                    "AR/AP through the clearing account",
                )

        for schedule in data.schedules:
            if schedule.effective_date <= batch.cutover_date:
                raise MigrationBatchError(
                    "schedule_date_invalid",
                    f"schedule {schedule.description!r} is dated "
                    f"{schedule.effective_date}; every schedule journal must "
                    f"be after the cutover date {batch.cutover_date}",
                )

        for item in data.opening_items:
            if item.issue_date > batch.cutover_date:
                raise MigrationBatchError(
                    "item_after_cutover",
                    f"opening item {item.external_id!r} is dated "
                    f"{item.issue_date}, after the cutover date "
                    f"{batch.cutover_date}",
                )

        clearing = await db.get(Account, batch.clearing_account_id)
        if clearing is None or not clearing.is_active:
            raise MigrationBatchError(
                "clearing_account_unavailable",
                f"batch clearing account {batch.clearing_account_id} is "
                "missing or inactive; it must be active when the batch starts",
            )

        # Resolve the TB's accounts now: a bad code refuses the batch while it
        # is still staged and nothing has posted. The schedule accounts are
        # resolved later, inside the atomic unit, so a failure after the TB
        # and items proves the rollback.
        await MigrationBatchService._resolve_legs(
            db, batch, opening_tb.postings
        )

    # ------------------------------------------------------------------
    # Posting the batch parts
    # ------------------------------------------------------------------

    @staticmethod
    async def _resolve_legs(
        db: AsyncSession,
        batch: MigrationBatch,
        postings: Sequence[CutoverPostingInput],
    ) -> list[PostingCreate]:
        """Resolve account codes to active, entity-owned posting legs."""
        legs: list[PostingCreate] = []
        for posting in postings:
            account = await CoaService.get_account_by_code(
                db, posting.account_code, entity_id=batch.entity_id
            )
            if account is None or not account.is_active:
                raise MigrationBatchError(
                    "account_missing",
                    f"account {posting.account_code!r} is missing, inactive, "
                    "or belongs to another entity",
                )
            legs.append(
                PostingCreate(
                    account_id=account.id,
                    debit_amount=posting.debit_amount,
                    credit_amount=posting.credit_amount,
                    description=posting.description,
                )
            )
        return legs

    @staticmethod
    async def _post_opening_tb(
        db: AsyncSession,
        batch: MigrationBatch,
        data: MigrationCommitRequest,
    ) -> Transaction:
        """Create and post the opening TB inside the batch transaction."""
        legs = await MigrationBatchService._resolve_legs(
            db, batch, data.opening_tb.postings
        )
        transaction = await TransactionService.create_transaction(
            db,
            TransactionCreate(
                description=data.opening_tb.description,
                effective_date=data.opening_tb.effective_date,
                currency=batch.currency,
                postings=legs,
                idempotency_key=_transaction_key(batch.id, "opening_tb"),
            ),
            entity_id=batch.entity_id,
            commit=False,
        )
        transaction.migration_batch_id = batch.id
        await db.flush()
        return await TransactionService.post_transaction(
            db,
            transaction.id,
            entity_id=batch.entity_id,
            commit=False,
            mirror=False,
        )

    @staticmethod
    async def _post_schedule(
        db: AsyncSession,
        batch: MigrationBatch,
        schedule,
        index: int,
    ) -> Transaction:
        """Create and post one future-dated schedule journal in the batch."""
        legs = await MigrationBatchService._resolve_legs(
            db, batch, schedule.postings
        )
        transaction = await TransactionService.create_transaction(
            db,
            TransactionCreate(
                description=schedule.description,
                effective_date=schedule.effective_date,
                currency=batch.currency,
                postings=legs,
                idempotency_key=_transaction_key(
                    batch.id, f"schedule:{index}"
                ),
            ),
            entity_id=batch.entity_id,
            commit=False,
        )
        transaction.migration_batch_id = batch.id
        await db.flush()
        return await TransactionService.post_transaction(
            db,
            transaction.id,
            entity_id=batch.entity_id,
            commit=False,
            mirror=False,
        )

    # ------------------------------------------------------------------
    # Rollback
    # ------------------------------------------------------------------

    @staticmethod
    async def rollback_batch(
        db: AsyncSession,
        batch_id: uuid.UUID,
        data: MigrationRollbackRequest,
        user_id: Optional[uuid.UUID] = None,
    ) -> MigrationCommitResult:
        """Reverse a posted batch and void its items in one transaction.

        Repeating a rollback on an already-reversed batch returns its existing
        result; a batch that is not posted is refused. The clearing account is
        reactivated so ordinary postings can use it again.
        """
        if data.approval is not None:
            _validate_approval(data.approval)

        batch = await MigrationBatchService._load_for_update(db, batch_id)
        if batch is None:
            raise MigrationBatchError(
                "not_found",
                f"migration batch {batch_id} does not exist",
                status_code=404,
            )
        if batch.status == "reversed":
            return await MigrationBatchService._result(db, batch, None)
        if batch.status != "posted":
            raise MigrationBatchError(
                "invalid_state",
                f"migration batch {batch_id} has status {batch.status!r}; "
                "only a posted batch can be rolled back",
                status_code=409,
            )

        reversing: list[Transaction] = []
        try:
            original_ids = list(
                (
                    await db.execute(
                        select(Transaction.id).where(
                            Transaction.migration_batch_id == batch.id,
                            Transaction.status == "posted",
                        )
                    )
                ).scalars().all()
            )
            for transaction_id in original_ids:
                reversing.append(
                    await TransactionService.reverse_transaction(
                        db,
                        transaction_id,
                        entity_id=batch.entity_id,
                        commit=False,
                        mirror=False,
                        migration_batch_id=batch.id,
                        # A batch rollback is an administrative inverse of
                        # the rows the batch itself posted, not a generic
                        # draft action; it owns those journals by batch id.
                        allow_invoice_owned=True,
                    )
                )

            items = list(
                (
                    await db.execute(
                        select(OpeningItem).where(
                            OpeningItem.batch_id == batch.id
                        )
                    )
                ).scalars().all()
            )
            for item in items:
                item.status = "void"

            batch.status = "reversed"
            batch.reversed_at = datetime.now(timezone.utc)
            batch.rollback_reason = data.reason

            clearing = await db.get(Account, batch.clearing_account_id)
            if clearing is not None:
                clearing.is_active = True

            # ---- The one and only commit ----
            await db.commit()
        except Exception as exc:
            try:
                await db.rollback()
            except Exception as rollback_exc:  # noqa: BLE001 — never mask
                logger.error(
                    "Rollback of migration batch %s also failed: %s",
                    batch_id,
                    rollback_exc,
                )
            status_code = getattr(exc, "status_code", None) or 422
            raise MigrationBatchError(
                "rollback_failed",
                f"migration batch {batch_id} rollback failed and was rolled "
                f"back; the batch is still posted: "
                f"{getattr(exc, 'message', None) or exc}",
                status_code=status_code,
            ) from exc

        await MigrationBatchService._mirror_transactions(
            db, [tx.id for tx in reversing], batch.entity_id
        )
        return await MigrationBatchService._result(db, batch, None)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    @staticmethod
    async def _load_for_update(
        db: AsyncSession, batch_id: uuid.UUID
    ) -> Optional[MigrationBatch]:
        """Load the batch row under a write lock."""
        result = await db.execute(
            select(MigrationBatch)
            .where(MigrationBatch.id == batch_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _counts(data: MigrationCommitRequest) -> dict[str, int]:
        """The batch's recorded shape."""
        ar_items = sum(
            1
            for item in data.opening_items
            if str(item.kind) in ("ar_invoice", "ar_credit")
        )
        ap_items = sum(
            1
            for item in data.opening_items
            if str(item.kind) in ("ap_bill", "ap_credit")
        )
        bank_items = sum(
            1
            for item in data.opening_items
            if str(item.kind) in ("bank_withdrawal", "bank_deposit")
        )
        return {
            "tb_lines": len(data.opening_tb.postings),
            "ar_items": ar_items,
            "ap_items": ap_items,
            "bank_items": bank_items,
            "schedules": len(data.schedules),
        }

    @staticmethod
    async def _result(
        db: AsyncSession,
        batch: MigrationBatch,
        statement_balances: Optional[dict[str, int]],
    ) -> MigrationCommitResult:
        """Recompute the verify proof and package the typed result."""
        verify = await MigrationVerifyService.verify(
            db, batch, statement_balances=statement_balances
        )
        stored = batch.counts or {}
        return MigrationCommitResult(
            batch_id=batch.id,
            status=batch.status,
            counts={str(key): int(value) for key, value in stored.items()},
            verify=verify,
        )

    @staticmethod
    async def _abort_commit(
        db: AsyncSession,
        batch_id: uuid.UUID,
        exc: BaseException,
    ) -> None:
        """Roll the failed attempt back and record ``failed`` separately."""
        try:
            await db.rollback()
            failed = await db.get(MigrationBatch, batch_id)
            if failed is None or failed.status in ("posted", "reversed"):
                return
            failed.status = "failed"
            await db.commit()
        except Exception as mark_exc:  # noqa: BLE001 — never mask the cause
            logger.error(
                "Could not roll back and mark migration batch %s failed "
                "after %s: %s",
                batch_id,
                exc,
                mark_exc,
            )

    @staticmethod
    def _as_batch_error(
        batch_id: uuid.UUID, exc: BaseException
    ) -> MigrationBatchError:
        """Wrap any failure as the typed refusal the service promises."""
        if isinstance(exc, MigrationBatchError):
            return exc
        status_code = getattr(exc, "status_code", None) or 422
        error_type = getattr(exc, "error_type", None) or "commit_failed"
        message = getattr(exc, "message", None) or str(exc)
        return MigrationBatchError(
            error_type,
            f"migration batch {batch_id} was rolled back; nothing posted: "
            f"{message}",
            status_code=status_code,
        )

    @staticmethod
    async def _mirror_batch(
        db: AsyncSession, batch: MigrationBatch
    ) -> None:
        """Mirror every journal the batch committed, best-effort."""
        ids = list(
            (
                await db.execute(
                    select(Transaction.id).where(
                        Transaction.migration_batch_id == batch.id
                    )
                )
            ).scalars().all()
        )
        await MigrationBatchService._mirror_transactions(
            db, ids, batch.entity_id
        )

    @staticmethod
    async def _mirror_transactions(
        db: AsyncSession,
        transaction_ids: Sequence[uuid.UUID],
        entity_id: Optional[uuid.UUID],
    ) -> None:
        """Mirror committed rows outside the atomic DB unit.

        A mirror outage never fails the commit or rollback: the ledger is the
        book, and the failed-mirror outbox already records what it could not
        deliver.
        """
        if not transaction_ids:
            return
        try:
            ledger = await get_ledger_for_entity(db, entity_id)
        except Exception as exc:  # noqa: BLE001 — mirrors are best effort
            logger.warning(
                "Could not resolve the Formance ledger for a committed "
                "migration batch: %s",
                exc,
            )
            return

        rows = list(
            (
                await db.execute(
                    select(Transaction)
                    .where(Transaction.id.in_(transaction_ids))
                    .options(selectinload(Transaction.postings))
                )
            ).scalars().all()
        )
        for row in rows:
            try:
                await TransactionService._post_to_formance(
                    db, row, ledger=ledger
                )
            except Exception as exc:  # noqa: BLE001 — already caught inside
                logger.warning(
                    "Failed to mirror committed transaction %s: %s",
                    row.id,
                    exc,
                )


__all__ = ["MigrationBatchError", "MigrationBatchService"]
