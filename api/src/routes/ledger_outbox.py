"""FastAPI router for the Formance mirror outbox (review finding 17).

A transaction is committed to Postgres before its Formance mirror is
attempted; a failed mirror is recorded here so it can be delivered later
instead of being dropped.

The queue is an operator surface, not a business one: a row carries the exact
``create_transaction`` payload of a journal, and a replay writes to the
company's Formance ledger. Reading it and forcing a replay are therefore
owner/admin operations (Kolega OUT-1). Before this they were available to any
authenticated user — a viewer could read every company's journal payloads and
trigger a global replay.

An entity-scoped read is not expressible here: ``ledger_outbox`` carries no
company column (only a ``transaction_id``), and the outbox service/model are
outside this workstream. The owner/admin gate is the safe boundary until the
row carries a scope; the missing column is recorded as residual.
"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.user import User
from src.services.ledger_outbox import LedgerOutboxService
from src.validators.ledger_outbox import (
    LedgerOutboxListResponse,
    LedgerOutboxReplayResponse,
)

router = APIRouter(prefix="/api/v1/ledger-outbox", tags=["Ledger Outbox"])


@router.get(
    "",
    response_model=LedgerOutboxListResponse,
    summary="List mirror requests awaiting delivery",
    status_code=status.HTTP_200_OK,
    responses={403: {"description": "Outbox access is owner/admin only"}},
)
async def list_outbox(
    status_filter: Optional[str] = Query(
        None,
        alias="status",
        description="Filter by status: pending, sent, failed",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> LedgerOutboxListResponse:
    """Return outbox rows, newest first.

    Kolega OUT-1: the rows expose journal payloads across every company, and
    the queue has no entity column to scope by, so the read is owner/admin.
    """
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
    responses={403: {"description": "Replay is owner/admin only"}},
)
async def replay_outbox(
    limit: int = Query(50, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> LedgerOutboxReplayResponse:
    """Drain the due pending rows once (backoff still applies).

    Runs automatically on API startup when a ledger is configured; this
    endpoint is the manual trigger (cron, operator, or a test).

    Kolega OUT-1: a replay is a global write to every company's ledger, so it
    is an owner/admin action — never something any authenticated user can
    trigger.
    """
    result = await LedgerOutboxService.replay_pending(db, limit=limit)
    return LedgerOutboxReplayResponse(**result)
