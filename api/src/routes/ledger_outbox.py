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

``ledger_outbox`` itself carries no company column (only a
``transaction_id``), so the read is scoped THROUGH the transaction it
mirrors (round-5 finding 6d36c1ba): an owner of one company no longer reads
the journal payloads — amounts, accounts, contacts, references — of another.
An outbox row whose transaction no longer exists is not attributable and is
never shown. A request the resolver cannot scope keeps the historic
legacy read, which is the NULL book on a deployment with no company rows.
"""

from __future__ import annotations

import re
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.ledger_outbox import LedgerOutbox
from src.models.transaction import Transaction
from src.models.user import User
from src.routes._entity_scope import entity_scope
from src.services.ledger_outbox import LedgerOutboxService
from src.validators.ledger_outbox import (
    LedgerOutboxEntry,
    LedgerOutboxListResponse,
    LedgerOutboxReplayResponse,
)

router = APIRouter(prefix="/api/v1/ledger-outbox", tags=["Ledger Outbox"])

#: A ledger error can quote the endpoint it failed to reach; the queue is an
#: operator surface but the response is still an API body, so URL credentials
#: and query strings are removed before the text leaves the service.
_URL_CREDENTIALS = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s:@]+(?::[^/\s@]*)?@")
_QUERY_STRING = re.compile(r"\?[^\s\"']+")


def _scrub_error(text: Optional[str]) -> Optional[str]:
    """Strip URL credentials/query strings from a stored delivery error."""
    if not text:
        return text
    scrubbed = _URL_CREDENTIALS.sub(r"\1***@", text)
    return _QUERY_STRING.sub("?<redacted>", scrubbed)


def _entry(row: LedgerOutbox) -> LedgerOutboxEntry:
    """The response shape of one row, with the error text scrubbed."""
    return LedgerOutboxEntry(
        id=row.id,
        transaction_id=row.transaction_id,
        ledger=row.ledger,
        reference=row.reference,
        status=row.status,
        attempts=row.attempts,
        last_error=_scrub_error(row.last_error),
        next_attempt_at=row.next_attempt_at,
        sent_at=row.sent_at,
        created_at=row.created_at,
    )


async def _scoped_page(
    db: AsyncSession,
    *,
    entity_id: uuid.UUID,
    status_filter: Optional[str],
    limit: int,
    offset: int,
) -> tuple[list[LedgerOutbox], int]:
    """One page of outbox rows whose transaction belongs to ``entity_id``.

    The outbox has no company column, so the scope is derived through the
    journal it mirrors. An inner join also hides rows whose transaction was
    deleted: those cannot be attributed to a book.
    """
    base = (
        select(LedgerOutbox)
        .join(Transaction, Transaction.id == LedgerOutbox.transaction_id)
        .where(Transaction.entity_id == entity_id)
    )
    count_stmt = (
        select(func.count())
        .select_from(LedgerOutbox)
        .join(Transaction, Transaction.id == LedgerOutbox.transaction_id)
        .where(Transaction.entity_id == entity_id)
    )
    if status_filter:
        base = base.where(LedgerOutbox.status == status_filter)
        count_stmt = count_stmt.where(LedgerOutbox.status == status_filter)

    base = (
        base.order_by(LedgerOutbox.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = list((await db.execute(base)).scalars().all())
    total = (await db.execute(count_stmt)).scalar_one()
    return rows, int(total)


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
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> LedgerOutboxListResponse:
    """Return the outbox rows of the resolved company, newest first.

    Kolega OUT-1: the rows expose journal payloads, so the read stays
    owner/admin. Round-5 finding 6d36c1ba: the rows are additionally scoped
    through their transaction, so an owner only reads their own company's
    payloads.
    """
    if scope is None:
        # Legacy deployment (no company rows): the historic read is the NULL
        # book. A resolved company never takes this path.
        rows, total = await LedgerOutboxService.list_entries(
            db,
            status=status_filter,
            limit=limit,
            offset=offset,
        )
    else:
        rows, total = await _scoped_page(
            db,
            entity_id=scope,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
        )
    return LedgerOutboxListResponse(
        items=[_entry(row) for row in rows], total=total
    )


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
