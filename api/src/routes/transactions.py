"""FastAPI router for Core General Ledger — Transaction + account drill-down endpoints."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.orchestrator import ApprovalRequiredError, ensure_approved
from src.services.transaction_service import (
    AccountNotFoundError,
    EntityScopeMismatchError,
    IdempotencyConflictError,
    TransactionNotFoundError,
    TransactionNotDraftError,
    TransactionService,
    UnbalancedTransactionError,
)
from src.validators.transaction import (
    TransactionCreate,
    TransactionListResponse,
    TransactionResponse,
)

# The transaction endpoints own the /api/v1/transactions prefix; the
# F37 account drill-down lives under /api/v1/accounts.  The exported
# ``router`` (registered once in src/index.py) is the composite of the
# two — FastAPI applies a router prefix to included routes, so the
# composite itself carries no prefix.
transactions_router = APIRouter(prefix="/api/v1/transactions", tags=["Transactions"])
accounts_router = APIRouter(prefix="/api/v1/accounts", tags=["Accounts"])


# ---------------------------------------------------------------------------
# POST / — Create transaction (Draft)
# ---------------------------------------------------------------------------

@transactions_router.post(
    "/",
    response_model=TransactionResponse,
    summary="Create a new transaction (Draft)",
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "Duplicate idempotency key"},
        422: {"description": "Unbalanced transaction or validation error"},
        404: {"description": "Referenced account not found"},
    },
)
async def create_transaction(
    data: TransactionCreate,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity scope for the draft (F20)"
    ),
    db: AsyncSession = Depends(get_db),
) -> TransactionResponse:
    """Create a transaction in Draft status. Requires idempotency_key."""
    try:
        transaction = await TransactionService.create_transaction(
            db, data, entity_id=entity_id
        )
        return TransactionService._transaction_to_response(transaction)
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except UnbalancedTransactionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{transaction_id}/post — Post transaction
# ---------------------------------------------------------------------------

@transactions_router.post(
    "/{transaction_id}/post",
    response_model=TransactionResponse,
    summary="Post a Draft transaction",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Transaction not found"},
        422: {"description": "Transaction not in Draft or unbalanced"},
    },
)
async def post_transaction(
    transaction_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity scope; a mismatched scope is a 403"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> TransactionResponse:
    """Post a Draft transaction — validates double-entry and assigns JE reference.

    The threshold gate is enforced here too (review findings 19 and 20): this
    route posts through the service, not ``approve_entry``, so without this
    check a client could create a draft and post it with no approval at all —
    a second door around the gate.
    """
    try:
        await ensure_approved(db, transaction_id, current_user.id)
        transaction = await TransactionService.post_transaction(
            db, transaction_id, entity_id=entity_id
        )
        return TransactionService._transaction_to_response(transaction)
    except ApprovalRequiredError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "approval_required",
                "approval_id": str(exc.approval_id),
                "message": str(exc),
            },
        )
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TransactionNotDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except UnbalancedTransactionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except EntityScopeMismatchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET / — List transactions
# ---------------------------------------------------------------------------

@transactions_router.get(
    "/",
    response_model=TransactionListResponse,
    summary="List transactions with optional filters",
    status_code=status.HTTP_200_OK,
)
async def list_transactions(
    status_filter: Optional[str] = Query(None, alias="status"),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    contact_id: Optional[uuid.UUID] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> TransactionListResponse:
    """List transactions, optionally filtered by status, date range, or contact."""
    transactions, total = await TransactionService.list_transactions(
        db,
        status=status_filter,
        date_from=date_from,
        date_to=date_to,
        contact_id=contact_id,
        limit=limit,
        offset=offset,
    )
    return TransactionListResponse(
        transactions=[
            TransactionService._transaction_to_response(t)
            for t in transactions
        ],
        total=total,
    )


# ---------------------------------------------------------------------------
# GET /{transaction_id} — Get transaction with postings
# ---------------------------------------------------------------------------

@transactions_router.get(
    "/{transaction_id}",
    response_model=TransactionResponse,
    summary="Get transaction by ID with all postings",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Transaction not found"}},
)
async def get_transaction(
    transaction_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> TransactionResponse:
    """Return a single transaction with its postings and account details."""
    transaction = await TransactionService.get_transaction(db, transaction_id)
    if transaction is None:
        raise HTTPException(status_code=404, detail=f"Transaction '{transaction_id}' not found")
    return TransactionService._transaction_to_response(transaction)


# ---------------------------------------------------------------------------
# POST /{transaction_id}/reverse — Reverse transaction
# ---------------------------------------------------------------------------

@transactions_router.post(
    "/{transaction_id}/reverse",
    response_model=TransactionResponse,
    summary="Reverse a Posted transaction",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Transaction not found"},
        422: {"description": "Transaction not in Posted status"},
    },
)
async def reverse_transaction(
    transaction_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity scope; a mismatched scope is a 403"
    ),
    db: AsyncSession = Depends(get_db),
) -> TransactionResponse:
    """Reverse a Posted transaction — creates a compensating entry and marks original as reversed."""
    try:
        reversing = await TransactionService.reverse_transaction(
            db, transaction_id, entity_id=entity_id
        )
        return TransactionService._transaction_to_response(reversing)
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TransactionNotDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /{transaction_id}/audit — Audit trail
# ---------------------------------------------------------------------------

@transactions_router.get(
    "/{transaction_id}/audit",
    summary="Get audit trail for a transaction",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Transaction not found"}},
)
async def get_audit_trail(
    transaction_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return the full audit trail for a transaction (creation, posting, any reversals)."""
    transaction = await TransactionService.get_transaction(db, transaction_id)
    if transaction is None:
        raise HTTPException(status_code=404, detail=f"Transaction '{transaction_id}' not found")

    audit_entries = [
        {
            "event": "created",
            "timestamp": transaction.created_at.isoformat(),
            "status": "draft",
        }
    ]

    if transaction.status in ("posted", "reversed") and transaction.recorded_at:
        audit_entries.append(
            {
                "event": "posted",
                "timestamp": transaction.recorded_at.isoformat(),
                "reference": transaction.reference,
                "status": "posted",
            }
        )

    if transaction.status == "reversed":
        audit_entries.append(
            {
                "event": "reversed",
                "timestamp": transaction.updated_at.isoformat(),
                "status": "reversed",
            }
        )

    return {
        "transaction_id": str(transaction.id),
        "audit_trail": audit_entries,
    }


# ---------------------------------------------------------------------------
# GET /api/v1/accounts/{code}/transactions — account drill-down (Contract F37)
# ---------------------------------------------------------------------------

@accounts_router.get(
    "/{code}/transactions",
    summary="List one account's posted transactions with a running balance",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Unknown or inactive account code"}},
)
async def list_account_transactions(
    code: str,
    entity_id: Optional[uuid.UUID] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    limit: int = Query(100, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Contract F37 — the drill-down behind a clicked report account code.

    Returns ``{code, name, items, running_balance_pence, count}`` for the
    account's posted + reversed transactions (entity-scoped; optional
    date window; newest first, each row carrying the per-item running
    ``balance_pence``). An unknown or inactive code is a 404
    ``{type: account_not_found}`` — never an empty 200.

    Contract F42: each item also carries ``contact_name`` (the
    counterparty joined on ``Transaction.contact_id``; ``None`` when the
    row is unstamped or the contact is unknown) — the route passes the
    service's items through unchanged.
    """
    result = await TransactionService.list_for_account(
        db,
        code,
        entity_id=entity_id,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
    )
    if result is None:
        return JSONResponse(
            status_code=404,
            content={
                "type": "account_not_found",
                "message": f"Account '{code}' not found or is inactive",
            },
        )
    return JSONResponse(status_code=200, content=jsonable_encoder(result))


# The exported router is the composite registered in src/index.py: the
# transaction endpoints under /api/v1/transactions and the F37 account
# drill-down under /api/v1/accounts.
router = APIRouter()
router.include_router(transactions_router)
router.include_router(accounts_router)
