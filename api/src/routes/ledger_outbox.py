"""FastAPI router for the Formance mirror outbox (review finding 17).

A transaction is committed to Postgres before its Formance mirror is
attempted; a failed mirror is recorded here so it can be delivered later
instead of being dropped. Reading the queue and forcing a replay are
authenticated operations (the router is mounted behind the JWT).
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.ledger_outbox import LedgerOutboxService
from src.validators.ledger_outbox import (
    LedgerOutboxListResponse,
    LedgerOutboxReplayResponse,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/ledger-outbox", tags=["Ledger Outbox"], route_class=PermissionRoute)


@router.get(
    "",
    response_model=LedgerOutboxListResponse,
    summary="List mirror requests awaiting delivery",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="ledger_outbox", access="read")
async def list_outbox(
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status: pending, sent, failed",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> LedgerOutboxListResponse:
    """Return outbox rows, newest first."""
    items, total = await LedgerOutboxService.list_entries(
        db,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    return LedgerOutboxListResponse(items=items, total=total)


@router.post(
    "/replay",
    response_model=LedgerOutboxReplayResponse,
    summary="Retry every due mirror now",
    status_code=status.HTTP_200_OK,
)
@isolated(auth="authenticated", scope="entity:required", module="ledger_outbox", access="write")
async def replay_outbox(
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> LedgerOutboxReplayResponse:
    """Drain the due pending rows once (backoff still applies).

    Runs automatically on API startup when a ledger is configured; this
    endpoint is the manual trigger (cron, operator, or a test).
    """
    result = await LedgerOutboxService.replay_pending(db, limit=limit)
    return LedgerOutboxReplayResponse(**result)
