"""Mode A cutover routes — atomic batch commit and rollback (Contract F-MA-03).

The two write paths a cutover needs: commit the whole batch in one database
transaction, or reverse a committed batch in one. Both return the typed
``MigrationCommitResult`` with the recomputed verify proof.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
)
from src.validators.migration import (
    MigrationCommitRequest,
    MigrationCommitResult,
    MigrationRollbackRequest,
)

router = APIRouter(prefix="/api/v1/migration", tags=["Migration"])


def _http_error(exc: MigrationBatchError) -> HTTPException:
    """Map the service's typed refusal to the HTTP contract."""
    return HTTPException(status_code=exc.status_code, detail=exc.message)


@router.post(
    "/batches/{batch_id}/commit",
    response_model=MigrationCommitResult,
    summary="Commit a Mode A cutover batch atomically",
    status_code=status.HTTP_200_OK,
    responses={
        200: {"description": "Batch posted (or already posted) and verified"},
        401: {"description": "Unauthenticated"},
        404: {"description": "Unknown batch"},
        409: {"description": "Wrong batch state (e.g. reversed)"},
        422: {"description": "Validation, approval or atomicity refusal"},
    },
)
async def commit_batch(
    batch_id: uuid.UUID,
    data: MigrationCommitRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MigrationCommitResult:
    """Post the opening TB, items and schedules in exactly one transaction."""
    try:
        return await MigrationBatchService.commit_batch(
            db, batch_id, data, user_id=current_user.id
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
        404: {"description": "Unknown batch"},
        409: {"description": "Wrong batch state (not posted)"},
        422: {"description": "Validation or rollback refusal"},
    },
)
async def rollback_batch(
    batch_id: uuid.UUID,
    data: MigrationRollbackRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MigrationCommitResult:
    """Reverse the batch's journals and void its items in one transaction."""
    try:
        return await MigrationBatchService.rollback_batch(
            db, batch_id, data, user_id=current_user.id
        )
    except MigrationBatchError as exc:
        raise _http_error(exc)


__all__ = ["router"]
