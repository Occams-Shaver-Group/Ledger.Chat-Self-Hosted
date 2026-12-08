"""FastAPI router for Manual Bank Reconciliation endpoints."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.bank_account import BankAccount
from src.models.reconciliation import ReconciliationSession
from src.models.user import User
from src.services.entity_service import (
    AmbiguousEntityError,
    NoActiveEntityError,
    resolve_required_entity_scope,
)
from src.services.reconciliation_service import (
    BankAccountNotFoundError,
    BankTransactionAlreadyMatchedError,
    BankTransactionNotFoundError,
    ReconciliationService,
    ReconciliationServiceError,
    SessionClosedError,
    SessionNotFoundError,
    TransactionNotFoundError,
)
from src.validators.reconciliation import (
    CreateAndMatchRequest,
    MatchRequest,
    ReconciliationMatchResponse,
    ReconciliationReport,
    ReconciliationSessionResponse,
    StartReconciliation,
)

router = APIRouter(prefix="/api/v1/reconciliation", tags=["Reconciliation"])

#: Financial writes are the reconciliation module's write floor plus the
#: accounting roles — every role that may move money, never a viewer. The
#: module matrix already names bookkeeper as the reconciliation floor; the
#: explicit dependency is defence in depth (and holds when the matrix is not
#: in the request path).
_FINANCIAL_WRITE = require_role("owner", "admin", "accountant", "bookkeeper")

#: Creating the ledger side of a match is a transaction write, not merely a
#: reconciliation action. A bookkeeper may match an existing draft; minting a
#: new journal entry needs the transaction floor (accountant and above).
_TRANSACTION_WRITE = require_role("owner", "admin", "accountant")


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The company a reconciliation request acts on (Contract F19).

    Explicit id wins; omitted resolves the single active company, and several
    active companies is a 409 — a match that omitted the scope must never
    reach another company's session.
    """
    try:
        return await resolve_required_entity_scope(db, entity_id)
    except (AmbiguousEntityError, NoActiveEntityError) as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc


async def _require_session_in_scope(
    db: AsyncSession,
    session_id: uuid.UUID,
    entity_id: Optional[uuid.UUID],
) -> None:
    """Refuse a session whose bank account belongs to another company.

    The session's company is its bank account's company (Kolega H13). A
    mismatch answers 404, like a missing id, so the other book's session is
    not disclosed. Only a resolved (non-NULL) scope needs the pre-read: a
    legacy deployment has no other company's rows.
    """
    if entity_id is None:
        return
    session = await db.get(ReconciliationSession, session_id)
    if session is None:
        raise HTTPException(
            status_code=404,
            detail=f"Reconciliation session '{session_id}' not found",
        )
    bank_account = await db.get(BankAccount, session.bank_account_id)
    account_entity = getattr(bank_account, "entity_id", None)
    if not isinstance(account_entity, uuid.UUID) or account_entity != entity_id:
        raise HTTPException(
            status_code=404,
            detail=f"Reconciliation session '{session_id}' not found",
        )


# ---------------------------------------------------------------------------
# POST /start — Start reconciliation session
# ---------------------------------------------------------------------------


@router.post(
    "/start",
    response_model=ReconciliationSessionResponse,
    summary="Start a new reconciliation session",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Bank account not found"},
        422: {"description": "Validation error"},
    },
)
async def start_session(
    data: StartReconciliation,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose bank account is reconciled. An account in "
            "another company's book answers 404."
        ),
    ),
    current_user: User = Depends(_FINANCIAL_WRITE),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationSessionResponse:
    """Start a reconciliation session for a bank account within a date range."""
    scope = await _resolve_scope(db, entity_id)
    if scope is not None:
        account = await db.get(BankAccount, data.bank_account_id)
        account_entity = getattr(account, "entity_id", None)
        if (
            account is None
            or not isinstance(account_entity, uuid.UUID)
            or account_entity != scope
        ):
            raise HTTPException(
                status_code=404,
                detail=f"Bank account '{data.bank_account_id}' not found",
            )
    try:
        return await ReconciliationService.start_session(db, data, entity_id=scope)
    except BankAccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ReconciliationServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{session_id}/match — One-to-one match
# ---------------------------------------------------------------------------


@router.post(
    "/{session_id}/match",
    response_model=ReconciliationMatchResponse,
    summary="Match one bank transaction to one ledger transaction",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Session, bank transaction, or ledger transaction not found"},
        422: {"description": "Session closed or bank transaction already reconciled"},
    },
)
async def match_one_to_one(
    session_id: uuid.UUID,
    data: MatchRequest,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book is reconciled. A session on another "
            "company's bank account answers 404."
        ),
    ),
    current_user: User = Depends(_FINANCIAL_WRITE),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationMatchResponse:
    """Match a single bank transaction to a single ledger transaction.

    Returns 422 if the amount differs (partial match). The match is still created.
    """
    if len(data.transaction_ids) != 1:
        raise HTTPException(
            status_code=422,
            detail="match endpoint requires exactly one transaction_id. Use match-many for multiple.",
        )

    scope = await _resolve_scope(db, entity_id)
    await _require_session_in_scope(db, session_id, scope)
    try:
        return await ReconciliationService.match_one_to_one(
            db,
            session_id=session_id,
            bank_transaction_id=data.bank_transaction_id,
            transaction_id=data.transaction_ids[0],
            entity_id=scope,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except SessionClosedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankTransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankTransactionAlreadyMatchedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ReconciliationServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{session_id}/match-many — One-to-many match
# ---------------------------------------------------------------------------


@router.post(
    "/{session_id}/match-many",
    response_model=list[ReconciliationMatchResponse],
    summary="Match one bank transaction to multiple ledger transactions",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Session, bank transaction, or ledger transaction not found"},
        422: {"description": "Session closed or bank transaction already reconciled"},
    },
)
async def match_one_to_many(
    session_id: uuid.UUID,
    data: MatchRequest,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book is reconciled. A session on another "
            "company's bank account answers 404."
        ),
    ),
    current_user: User = Depends(_FINANCIAL_WRITE),
    db: AsyncSession = Depends(get_db),
) -> list[ReconciliationMatchResponse]:
    """Match a single bank transaction to one or more ledger transactions.

    Use this when a single bank deposit covers multiple invoices, for example.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_session_in_scope(db, session_id, scope)
    try:
        return await ReconciliationService.match_one_to_many(
            db,
            session_id=session_id,
            bank_transaction_id=data.bank_transaction_id,
            transaction_ids=data.transaction_ids,
            entity_id=scope,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except SessionClosedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankTransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankTransactionAlreadyMatchedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ReconciliationServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{session_id}/create-and-match — Create GL transaction + match
# ---------------------------------------------------------------------------


@router.post(
    "/{session_id}/create-and-match",
    response_model=ReconciliationMatchResponse,
    summary="Create a new ledger transaction and match it to a bank line",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Session or bank transaction not found"},
        422: {"description": "Session closed or validation error"},
    },
)
async def create_and_match(
    session_id: uuid.UUID,
    data: CreateAndMatchRequest,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book is reconciled. A session on another "
            "company's bank account answers 404."
        ),
    ),
    current_user: User = Depends(_TRANSACTION_WRITE),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationMatchResponse:
    """Create a new double-entry transaction and immediately match it to a bank line.

    This path mints a journal entry, so it requires the transactions write
    floor (accountant), not the reconciliation floor (bookkeeper). The bank
    transaction must not already be reconciled. The created entry is a ledger
    posting: the authenticated actor is passed through and the same approval
    threshold applies before it may post.
    """
    scope = await _resolve_scope(db, entity_id)
    try:
        return await ReconciliationService.create_and_match(
            db,
            session_id,
            data,
            user_id=current_user.id,
            entity_id=scope,
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except SessionClosedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankTransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except BankTransactionAlreadyMatchedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ReconciliationServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /{session_id}/status — Session status
# ---------------------------------------------------------------------------


@router.get(
    "/{session_id}/status",
    response_model=ReconciliationSessionResponse,
    summary="Get reconciliation session status",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Session not found"}},
)
async def get_session_status(
    session_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose session is read; another company's session "
            "answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationSessionResponse:
    """Return the current status of a reconciliation session with updated counts."""
    scope = await _resolve_scope(db, entity_id)
    await _require_session_in_scope(db, session_id, scope)
    try:
        return await ReconciliationService.get_session_status(
            db, session_id, entity_id=scope
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{session_id}/close — Close session
# ---------------------------------------------------------------------------


@router.post(
    "/{session_id}/close",
    response_model=ReconciliationSessionResponse,
    summary="Close a reconciliation session",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Session not found"},
        422: {"description": "Session already closed"},
    },
)
async def close_session(
    session_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose session is closed; another company's session "
            "answers 404."
        ),
    ),
    current_user: User = Depends(_FINANCIAL_WRITE),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationSessionResponse:
    """Close a reconciliation session. No further matches can be added."""
    scope = await _resolve_scope(db, entity_id)
    await _require_session_in_scope(db, session_id, scope)
    try:
        return await ReconciliationService.close_session(
            db, session_id, entity_id=scope
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except SessionClosedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /{session_id}/report — Reconciliation report
# ---------------------------------------------------------------------------


@router.get(
    "/{session_id}/report",
    response_model=ReconciliationReport,
    summary="Generate reconciliation report",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Session not found"}},
)
async def get_report(
    session_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose report is read; another company's session "
            "answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> ReconciliationReport:
    """Generate a full reconciliation report for the session.

    Includes opening/closing balances, matched net amount, difference,
    and all match details.
    """
    scope = await _resolve_scope(db, entity_id)
    await _require_session_in_scope(db, session_id, scope)
    try:
        return await ReconciliationService.generate_report(
            db, session_id, entity_id=scope
        )
    except SessionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
