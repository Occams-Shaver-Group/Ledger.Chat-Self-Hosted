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

import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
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
    MigrationApprovalRequest,
    MigrationApprovalResult,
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
    ``invalid_state``, ``commit_failed``, ``migration_verify_failed``, ...).
    ``details`` carries a machine-readable payload when the refusal has one
    — the verify report on ``migration_verify_failed`` — so a chat/MCP
    caller can show the residuals instead of only the sentence.
    """

    status_code: int = 422
    error_type: str = "migration_batch_invalid"

    def __init__(
        self,
        error_type: str = "migration_batch_invalid",
        message: Optional[str] = None,
        *,
        status_code: Optional[int] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.error_type = error_type
        self.message = message or error_type
        self.details = details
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


def _validate_approval(
    approval: Optional[ApprovalInput],
    *,
    expected_hash: Optional[str] = None,
) -> ApprovalInput:
    """Require a named, scoped, hash-backed approval.

    ``expected_hash`` binds the approval to the exact cutover payload: when
    supplied, the supplied hash must equal it (constant-time), so a fixed
    ``'0' * 64`` — or an approval copied from a different batch or a
    different set of numbers — no longer satisfies the gate. Callers that
    have no canonical payload to verify (the optional rollback approval)
    omit it and keep the format check.
    """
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
    supplied = _require_hex64(approval.hash, "approval hash")
    if expected_hash is not None and not hmac.compare_digest(
        expected_hash, supplied
    ):
        raise MigrationBatchError(
            "approval_hash_mismatch",
            "approval.hash does not match this cutover: it must be the "
            "SHA-256 of the canonical approval payload (batch id, cutover "
            "date, currency, opening TB, items, schedules, freeze proof and "
            "approval name/scope/time). Recompute it with "
            "MigrationBatchService.approval_digest(batch, data); an "
            "approval for any other batch or any other numbers is refused.",
        )
    return approval


def _approved_at(approval: ApprovalInput) -> datetime:
    """The approval time as an aware UTC timestamp."""
    at = approval.at or datetime.now(timezone.utc)
    if at.tzinfo is None:
        return at.replace(tzinfo=timezone.utc)
    return at


def _approval_digest(
    batch: MigrationBatch, data: MigrationCommitRequest
) -> str:
    """SHA-256 of the canonical cutover payload the approval covers.

    The hash in ``ApprovalInput`` used to be evidence the server could not
    interpret, so any 64-hex string satisfied the gate. This digest is the
    payload itself, rendered deterministically: an approval issued for this
    batch and these numbers verifies; the same string replayed against a
    different amount, date, item, schedule or freeze proof does not. The
    approval's own ``hash`` is excluded (it is the value being compared) and
    ``statement_balances`` is excluded (a verification input, not a posting).
    """
    approval = data.approval
    payload = {
        "batch_id": str(batch.id),
        "entity_id": str(batch.entity_id),
        "cutover_date": batch.cutover_date.isoformat(),
        "currency": getattr(batch, "currency", None),
        "tax_basis": getattr(batch, "tax_basis", None),
        "manifest_hash": getattr(batch, "manifest_hash", None),
        "opening_tb": data.opening_tb.model_dump(mode="json"),
        "opening_items": [
            item.model_dump(mode="json") for item in data.opening_items
        ],
        "schedules": [
            schedule.model_dump(mode="json") for schedule in data.schedules
        ],
        "freeze_proof_hash": (data.freeze_proof_hash or "").strip(),
        "approval": {
            "name": approval.name if approval is not None else "",
            "scope": approval.scope if approval is not None else "",
            "at": (
                approval.model_dump(mode="json").get("at")
                if approval is not None
                else None
            ),
        },
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _payload_digest(
    batch: MigrationBatch, data: MigrationCommitRequest
) -> str:
    """SHA-256 of the numbers the approver must sign.

    Unlike ``_approval_digest`` this excludes the approval metadata, so an
    approver can compute it before the commit body (and its approval name,
    scope and timestamp) exists. It covers the batch identity, cutover,
    currency, tax basis, manifest, opening TB, items, schedules and freeze
    proof — every number that changes what posts.
    """
    payload = {
        "batch_id": str(batch.id),
        "entity_id": str(batch.entity_id),
        "cutover_date": batch.cutover_date.isoformat(),
        "currency": getattr(batch, "currency", None),
        "tax_basis": getattr(batch, "tax_basis", None),
        "manifest_hash": getattr(batch, "manifest_hash", None),
        "opening_tb": data.opening_tb.model_dump(mode="json"),
        "opening_items": [
            item.model_dump(mode="json") for item in data.opening_items
        ],
        "schedules": [
            schedule.model_dump(mode="json") for schedule in data.schedules
        ],
        "freeze_proof_hash": (data.freeze_proof_hash or "").strip(),
    }
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _load_independent_approver(
    db: AsyncSession,
    batch: MigrationBatch,
    user_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """Return the approver recorded by the approval endpoint.

    The approval is a row-level fact written by a *different* authenticated
    request (``POST /batches/{id}/approve``).  It is not a name or id in the
    commit body, so one operator can no longer approve their own cutover by
    typing another user's id (Kolega MIG-2).
    """
    if user_id is None:
        # Legacy internal callers predate the approval endpoint; they keep
        # the old shape and are not the externally reachable commit path.
        return None
    approver_id = getattr(batch, "approval_approver_id", None)
    if not isinstance(approver_id, uuid.UUID):
        raise MigrationBatchError(
            "approval_required",
            "this cutover has no recorded approval: a second authenticated "
            "user must approve the staged batch before it can be committed.",
        )
    if approver_id == user_id:
        raise MigrationBatchError(
            "approval_separation_required",
            "the approver must be a different user from the committer; "
            "a cutover cannot be approved by the person posting it.",
        )
    from src.models.user import User

    approver = await db.get(User, approver_id)
    if approver is None or not getattr(approver, "is_active", False):
        raise MigrationBatchError(
            "approval_required",
            "the recorded approver no longer exists or is inactive.",
        )
    return approver_id


class MigrationBatchService:
    """Stateless service for one cutover batch's commit and rollback."""

    # ------------------------------------------------------------------
    # Read / dry run (F-MA-04)
    # ------------------------------------------------------------------

    @staticmethod
    async def get_batch(
        db: AsyncSession,
        batch_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> MigrationBatch:
        """Load one batch, or refuse it with the service's typed 404.

        ``entity_id`` is the caller's resolved company. A batch owned by a
        different company answers the SAME 404 as a missing id (the typed
        ``not_found``), so the read cannot be used to confirm that another
        company's batch exists. Omitting it keeps the historic unscoped read
        for the legacy/single-company callers; the routes that serve a
        selected company pass the resolved scope.
        """
        batch = await db.get(MigrationBatch, batch_id)
        if batch is None or (
            entity_id is not None and batch.entity_id != entity_id
        ):
            raise MigrationBatchError(
                "not_found",
                f"migration batch {batch_id} does not exist",
                status_code=404,
            )
        return batch

    @staticmethod
    def approval_digest(
        batch: MigrationBatch, data: MigrationCommitRequest
    ) -> str:
        """The canonical approval hash for this batch and payload.

        Exposed so an approver (or the skill that prepares the commit) can
        compute the value ``approval.hash`` must carry: SHA-256 over the
        batch identity and the exact opening TB, items, schedules, freeze
        proof and approval metadata, in canonical JSON.
        """
        return _approval_digest(batch, data)

    @staticmethod
    def payload_digest(
        batch: MigrationBatch, data: MigrationCommitRequest
    ) -> str:
        """The digest an approver signs; commit rechecks it."""
        return _payload_digest(batch, data)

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

            if item.contact_id is not None:
                contact = await db.get(Contact, item.contact_id)
                if contact is None:
                    errors.append(
                        f"opening item {item.external_id!r}: contact "
                        f"{item.contact_id} does not exist"
                    )
                elif contact.entity_id != batch.entity_id:
                    errors.append(
                        f"opening item {item.external_id!r}: contact "
                        f"{item.contact_id} belongs to another entity"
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
    # Four-eyes approval
    # ------------------------------------------------------------------

    @staticmethod
    async def approve_batch(
        db: AsyncSession,
        batch_id: uuid.UUID,
        data: MigrationApprovalRequest,
        user_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> MigrationApprovalResult:
        """Record a second user's approval of a staged batch.

        The row is written only by this authenticated call; commit then
        verifies the recorded id, its active user and that it differs from
        the committer. A second approval does not overwrite the first.
        """
        batch = await MigrationBatchService._load_for_update(
            db, batch_id, entity_id=entity_id
        )
        if batch is None:
            raise MigrationBatchError(
                "not_found",
                f"migration batch {batch_id} does not exist",
                status_code=404,
            )
        if batch.status not in _COMMITTABLE_STATUSES:
            raise MigrationBatchError(
                "invalid_state",
                f"migration batch {batch_id} has status {batch.status!r}; "
                "only a staged or failed batch can be approved",
                status_code=409,
            )
        from src.models.user import User

        approver = await db.get(User, user_id)
        if approver is None or not getattr(approver, "is_active", False):
            raise MigrationBatchError(
                "approval_required",
                "the approving user does not exist or is inactive",
            )
        if not data.payload_hash:
            raise MigrationBatchError(
                "approval_payload_required",
                "the approval must name the exact payload digest the approver "
                "signed; a batch cannot be approved against unspecified numbers.",
            )
        existing = getattr(batch, "approval_approver_id", None)
        if isinstance(existing, uuid.UUID) and existing != user_id:
            raise MigrationBatchError(
                "already_approved",
                f"migration batch {batch_id} was already approved by "
                "another user; the recorded approval is not overwritten.",
                status_code=409,
            )
        batch.approval_approver_id = user_id
        batch.approval_at = datetime.now(timezone.utc)
        batch.approval_scope = data.scope
        batch.approval_payload_hash = data.payload_hash
        batch.approval_name = (
            getattr(approver, "display_name", None)
            or getattr(approver, "email", None)
            or str(user_id)
        )
        await db.commit()
        await db.refresh(batch)
        return MigrationApprovalResult(
            batch_id=batch.id,
            approver_user_id=user_id,
            approver_name=batch.approval_name,
            scope=batch.approval_scope,
            approved_at=batch.approval_at,
            payload_hash=batch.approval_payload_hash,
        )

    # ------------------------------------------------------------------
    # Commit
    # ------------------------------------------------------------------

    @staticmethod
    async def commit_batch(
        db: AsyncSession,
        batch_id: uuid.UUID,
        data: MigrationCommitRequest,
        user_id: Optional[uuid.UUID] = None,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> MigrationCommitResult:
        """Commit the whole cutover in exactly one database transaction.

        A ``posted`` batch returns its existing result without posting again;
        a ``reversed`` batch is refused; ``staged`` and ``failed`` batches may
        be committed (a retry is safe because every journal key is derived
        from the batch id).

        ``entity_id`` is the caller's resolved company: a batch belonging to
        another company answers the same typed 404 as a missing one, before
        its status or payload is read. ``entity_id=None`` keeps the historic
        unscoped call for a legacy caller.

        Structural validation that needs the batch row — approval, freeze
        proof, dates, the TB control-account ban and account resolution for
        the TB — happens before anything is written, so a refusal leaves the
        batch ``staged`` with no ledger rows.
        """
        batch = await MigrationBatchService._load_for_update(
            db, batch_id, entity_id=entity_id
        )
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

        approval = _validate_approval(
            data.approval,
            expected_hash=_approval_digest(batch, data),
        )
        approver_id = await _load_independent_approver(db, batch, user_id)
        await MigrationBatchService._preflight(db, batch, data)
        recorded_payload_hash = getattr(
            batch, "approval_payload_hash", None
        )
        if not recorded_payload_hash:
            raise MigrationBatchError(
                "approval_payload_required",
                "the recorded approval does not name the payload it signed; "
                "a second user must approve the exact opening TB, items and "
                "schedules (migration.approve payload_hash).",
            )
        expected_payload_hash = _payload_digest(batch, data)
        if not hmac.compare_digest(
            str(recorded_payload_hash).strip(), expected_payload_hash
        ):
            raise MigrationBatchError(
                "approval_payload_mismatch",
                "the approved payload differs from this commit's numbers; "
                "the approval signs the exact cutover, not merely the batch.",
            )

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

            # ---- Prove the cutover before committing it ----
            # The verify report reads the rows this transaction just
            # flushed, so a deliberate mismatch — an unbalanced probe, or a
            # caller-supplied bank statement the book disagrees with — is
            # caught while the rollback can still take the whole batch with
            # it. Committing first and reporting ``verify.ok: false``
            # afterwards left a posted cutover nobody had proved.
            verify = await MigrationVerifyService.verify(
                db, batch, statement_balances=data.statement_balances
            )
            if not verify.ok:
                raise MigrationBatchError(
                    "migration_verify_failed",
                    f"migration batch {batch_id} was rolled back; nothing "
                    "posted: verification failed with variance "
                    f"{verify.variance} (ar_parity {verify.ar_parity}, "
                    f"ap_parity {verify.ap_parity}, clearing_balance "
                    f"{verify.clearing_balance}, bank_identity "
                    f"{verify.bank_identity})",
                    details={"verify": verify.model_dump(mode="json")},
                )

            counts = MigrationBatchService._counts(data)
            batch.status = "posted"
            # The approval endpoint's recorded identity/scope/time are the
            # evidence; the commit body's approval is a payload checksum.
            if not batch.approval_name:
                batch.approval_name = approval.name
            if batch.approval_at is None:
                batch.approval_at = _approved_at(approval)
            if not batch.approval_scope:
                batch.approval_scope = approval.scope
            batch.approval_hash = approval.hash
            if approver_id is not None:
                batch.approval_approver_id = approver_id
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

            # Contract F1: a successful cutover commit ends migration_mode
            # for the batch's entity in the same DB transaction. A failed
            # commit/rollback leaves the flag untouched.
            try:
                entity = await db.get(Entity, batch.entity_id)
                if entity is not None and (
                    getattr(entity, "migration_mode", False) is True
                ):
                    entity.migration_mode = False
            except Exception:  # noqa: BLE001 — never mask the cutover commit
                pass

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
        supplied_freeze = _require_hex64(
            data.freeze_proof_hash, "freeze_proof_hash"
        )
        # A staged batch may already record the freeze proof it was built
        # from. Commit must present THAT proof: accepting a fresh 64-hex
        # value here let a caller swap the evidence after staging, which made
        # the field unverifiable.
        staged_freeze = getattr(batch, "freeze_proof_hash", None)
        if not staged_freeze:
            raise MigrationBatchError(
                "freeze_proof_required",
                "the batch carries no freeze proof from staging; a cutover "
                "cannot be committed against an unfrozen source.",
            )
        if staged_freeze:
            if not hmac.compare_digest(
                str(staged_freeze).strip(), supplied_freeze
            ):
                raise MigrationBatchError(
                    "freeze_proof_mismatch",
                    f"freeze_proof_hash {supplied_freeze} differs from the "
                    f"proof recorded when batch {batch.id} was staged; the "
                    "cutover is committed against the freeze it was "
                    "extracted from, never a replacement.",
                )

        # A cutover posts an opening position, not an adjustment to a live
        # book. Refuse a target that already has ordinary postings so a second
        # cutover cannot layer a second set of opening balances on the first.
        existing = await db.scalar(
            select(func.count())
            .select_from(Transaction)
            .outerjoin(
                MigrationBatch,
                MigrationBatch.id == Transaction.migration_batch_id,
            )
            .where(
                Transaction.entity_id == batch.entity_id,
                Transaction.status.in_(("draft", "posted")),
                or_(
                    Transaction.migration_batch_id.is_(None),
                    MigrationBatch.status == "posted",
                ),
            )
        )
        if existing:
            raise MigrationBatchError(
                "target_not_empty",
                f"entity {batch.entity_id} already has {int(existing)} "
                "ordinary transaction(s); a Mode A cutover needs an empty "
                "book. Create a fresh entity for this migration.",
                status_code=409,
            )

        seen_items: set[tuple[str, str]] = set()
        for item in data.opening_items:
            key = (item.source_system, item.external_id)
            if key in seen_items:
                raise MigrationBatchError(
                    "duplicate_opening_item",
                    f"opening item {item.external_id!r} from "
                    f"{item.source_system!r} appears more than once in the "
                    "commit payload",
                )
            seen_items.add(key)

        bank_codes = {
            item.bank_account_code
            for item in data.opening_items
            if item.kind in BANK_KINDS
        }
        if bank_codes:
            supplied = set(data.statement_balances or {})
            missing_banks = sorted(bank_codes - supplied)
            if missing_banks:
                raise MigrationBatchError(
                    "bank_proof_required",
                    "bank opening items need statement balances for "
                    f"{', '.join(missing_banks)}; the bank identity cannot be "
                    "proved without them",
                )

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
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> MigrationCommitResult:
        """Reverse a posted batch and void its items in one transaction.

        Repeating a rollback on an already-reversed batch returns its existing
        result; a batch that is not posted is refused. The clearing account is
        reactivated so ordinary postings can use it again.

        ``entity_id`` scopes the operation to the caller's company: another
        company's batch answers the same typed 404 as a missing one, so a
        leaked batch id cannot reverse it.

        ``user_id`` is the authenticated caller. A reversal is an
        administrative act on a company's opening ledger, so it is refused
        without an identity and the id is recorded in ``reversed_by``; an
        unknown or inactive user is refused too. A second approver for the
        rollback is deliberately NOT required in this slice (the commit's
        four-eyes gate covers posting, not unwinding).
        """
        if data.approval is not None:
            _validate_approval(data.approval)

        batch = await MigrationBatchService._load_for_update(
            db, batch_id, entity_id=entity_id
        )
        if batch is None:
            raise MigrationBatchError(
                "not_found",
                f"migration batch {batch_id} does not exist",
                status_code=404,
            )
        if batch.status not in ("posted", "reversed"):
            raise MigrationBatchError(
                "invalid_state",
                f"migration batch {batch_id} has status {batch.status!r}; "
                "only a posted batch can be rolled back",
                status_code=409,
            )
        if user_id is None:
            raise MigrationBatchError(
                "authentication_required",
                "rolling back a migration batch reverses a company's "
                "opening ledger; an authenticated user is required and the "
                "caller's id is recorded in reversed_by",
                status_code=401,
            )
        from src.models.user import User

        reverser = await db.get(User, user_id)
        if reverser is None or not getattr(reverser, "is_active", False):
            raise MigrationBatchError(
                "authentication_required",
                "the user rolling back this migration batch does not exist "
                "or is inactive; the reversal is not recorded anonymously",
                status_code=401,
            )
        if batch.status == "reversed":
            return await MigrationBatchService._result(db, batch, None)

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
                        allow_batch_owned=True,
                        # The inverse belongs to the cutover's period, not to
                        # the day the operator pressed rollback: a reversal
                        # dated today would restate a later period.
                        effective_date=batch.cutover_date,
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
            batch.reversed_by = user_id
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
        db: AsyncSession,
        batch_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[MigrationBatch]:
        """Load the batch row under a write lock, scoped to one company.

        The entity predicate is part of the locking SELECT, not a check after
        it, so a caller can never lock (and then act on) another company's
        batch. The loaded row is compared again in Python: the SQL predicate
        is the boundary, and the comparison is the cheap assertion that a
        driver or a stubbed session did not hand back a foreign row.
        """
        # Flush pending changes first: a caller that has just recorded the
        # approver's payload digest must not have the locking SELECT refresh
        # it away. The session is autoflush=False by design.
        await db.flush()
        stmt = select(MigrationBatch).where(
            MigrationBatch.id == batch_id
        )
        if entity_id is not None:
            stmt = stmt.where(MigrationBatch.entity_id == entity_id)
        # Refresh any object already in the identity map, so the status this
        # caller decides on is the row the lock just read, not a stale copy.
        stmt = stmt.execution_options(populate_existing=True)
        result = await db.execute(stmt.with_for_update())
        batch = result.scalar_one_or_none()
        if (
            batch is not None
            and entity_id is not None
            and batch.entity_id != entity_id
        ):
            return None
        return batch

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
