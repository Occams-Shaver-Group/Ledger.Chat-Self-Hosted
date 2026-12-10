"""Mode A cutover routes — atomic batch commit and rollback (Contract F-MA-03).

The two write paths a cutover needs: commit the whole batch in one database
transaction, or reverse a committed batch in one. Both return the typed
``MigrationCommitResult`` with the recomputed verify proof.

Kolega MIG-1: a cutover posts an opening trial balance for a whole company
and a rollback reverses it. Both are owner/admin operations (the
``migration:write`` gate the module matrix names as admin): a viewer or an
accountant has no business rewriting the opening ledger, and the routes used
to carry only the router's authentication.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.user import User
from src.routes._entity_scope import entity_scope
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
)
from src.services.opening_item_service import (
    OpeningItemError,
    OpeningItemService,
)
from src.validators.migration import (
    MigrationApprovalRequest,
    MigrationApprovalResult,
    MigrationCommitRequest,
    MigrationCommitResult,
    MigrationPayloadDigest,
    MigrationRollbackRequest,
    OpeningItemSettleRequest,
    OpeningItemSettlementResult,
)

router = APIRouter(prefix="/api/v1/migration", tags=["Migration"])


def _http_error(exc: Exception) -> HTTPException:
    """Map a typed service refusal to the HTTP contract.

    A refusal that carries details — the verify report behind
    ``migration_verify_failed`` — returns them in the body so the caller can
    read every residual, not only the sentence. Refusals without details
    keep the historic string ``detail``. Both the batch service's
    ``MigrationBatchError`` and the opening-item service's
    ``OpeningItemError`` carry the same ``status_code`` / ``error_type`` /
    ``message`` shape, so one mapping serves both.
    """
    details = getattr(exc, "details", None)
    message = getattr(exc, "message", str(exc))
    error_type = getattr(exc, "error_type", None)
    status_code = getattr(exc, "status_code", 422)
    if details is not None:
        return HTTPException(
            status_code=status_code,
            detail={
                "error": message,
                "error_type": error_type,
                "details": details,
            },
        )
    return HTTPException(status_code=status_code, detail=message)


@router.post(
    "/batches/{batch_id}/commit",
    response_model=MigrationCommitResult,
    summary="Commit a Mode A cutover batch atomically",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Batch posted (or already posted) and verified"},
        401: {"description": "Unauthenticated"},
        403: {"description": "Commit is owner/admin only"},
        404: {"description": "Unknown batch"},
        409: {"description": "Wrong batch state (e.g. reversed)"},
        422: {"description": "Validation, approval or atomicity refusal"},
    },
)
async def commit_batch(
    batch_id: uuid.UUID,
    data: MigrationCommitRequest,
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> MigrationCommitResult:
    """Post the opening TB, items and schedules in exactly one transaction.

    Kolega MIG-1: owner/admin only.
    """
    try:
        return await MigrationBatchService.commit_batch(
            db, batch_id, data, user_id=current_user.id, entity_id=scope
        )
    except MigrationBatchError as exc:
        raise _http_error(exc)


@router.post(
    "/batches/{batch_id}/payload-digest",
    response_model=MigrationPayloadDigest,
    summary="Return the digest an approver signs for this payload",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Digest computed"},
        403: {"description": "Owner/admin only"},
        404: {"description": "Unknown batch"},
    },
)
async def payload_digest(
    batch_id: uuid.UUID,
    data: MigrationCommitRequest,
    _current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> MigrationPayloadDigest:
    """Compute the exact digest for a payload without posting or approving."""
    try:
        batch = await MigrationBatchService.get_batch(
            db, batch_id, entity_id=scope
        )
        return MigrationPayloadDigest(
            batch_id=batch.id,
            payload_hash=MigrationBatchService.payload_digest(batch, data),
        )
    except MigrationBatchError as exc:
        raise _http_error(exc)


@router.post(
    "/batches/{batch_id}/approve",
    response_model=MigrationApprovalResult,
    summary="Record a second user's approval of a staged cutover",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Approval recorded"},
        403: {"description": "Approval is owner/admin only"},
        404: {"description": "Unknown batch"},
        409: {"description": "Batch not approvable, or already approved by another user"},
    },
)
async def approve_batch(
    batch_id: uuid.UUID,
    data: MigrationApprovalRequest,
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> MigrationApprovalResult:
    """Record a second authenticated user's four-eyes approval.

    The committer cannot self-approve: commit verifies the recorded id is a
    different active user, not a value copied into the commit body.
    """
    try:
        return await MigrationBatchService.approve_batch(
            db, batch_id, data, current_user.id, entity_id=scope
        )
    except MigrationBatchError as exc:
        raise _http_error(exc)


@router.post(
    "/batches/{batch_id}/rollback",
    response_model=MigrationCommitResult,
    summary="Roll a posted Mode A cutover batch back atomically",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Batch reversed (or already reversed) and verified"},
        401: {"description": "Unauthenticated"},
        403: {"description": "Rollback is owner/admin only"},
        404: {"description": "Unknown batch"},
        409: {"description": "Wrong batch state (not posted)"},
        422: {"description": "Validation or rollback refusal"},
    },
)
async def rollback_batch(
    batch_id: uuid.UUID,
    data: MigrationRollbackRequest,
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> MigrationCommitResult:
    """Reverse the batch's journals and void its items in one transaction.

    Kolega MIG-1: owner/admin only — a reversal is as large a write as the
    commit it undoes.
    """
    try:
        return await MigrationBatchService.rollback_batch(
            db, batch_id, data, user_id=current_user.id, entity_id=scope
        )
    except MigrationBatchError as exc:
        raise _http_error(exc)


@router.post(
    "/opening-items/{item_id}/settle",
    response_model=OpeningItemSettlementResult,
    summary="Settle an opening AR/AP item with a receipt or payment",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Settlement posted (or the existing one returned)"},
        401: {"description": "Unauthenticated"},
        403: {"description": "Settlement is owner/admin only"},
        404: {"description": "Unknown or out-of-scope opening item"},
        409: {"description": "Batch not posted, item not open, or key conflict"},
        422: {"description": "Validation or settlement refusal"},
    },
)
async def settle_opening_item(
    item_id: uuid.UUID,
    data: OpeningItemSettleRequest,
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> OpeningItemSettlementResult:
    """Post a balanced receipt/payment against one opening AR/AP item.

    Same authentication and book scope as commit/rollback: settling changes
    an opening balance's sub-ledger and the AR/AP control, so it is an
    owner/admin operation. The service refuses bank items (reconciliation
    owns those), overpayments, a non-posted batch, and any retry whose
    idempotency key does not encode the same settlement.
    """
    try:
        return await OpeningItemService.settle_item(
            db,
            item_id,
            data,
            current_user.id,
            entity_id=scope,
        )
    except (OpeningItemError, MigrationBatchError) as exc:
        raise _http_error(exc)


__all__ = ["router"]
