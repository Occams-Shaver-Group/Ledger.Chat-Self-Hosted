"""FastAPI router for Core General Ledger — Transaction + account drill-down endpoints."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, require_role
from src.models.user import User
from src.services.entity_service import (
    AmbiguousEntityError,
    NoActiveEntityError,
    resolve_required_entity_scope,
)
from src.services.orchestrator import (
    ApprovalRequiredError,
    CounterpartyRequiredError,
    DuplicateDocumentError,
    ensure_approved,
)
from src.services.transaction_service import (
    AccountNotFoundError,
    EntityScopeMismatchError,
    IdempotencyConflictError,
    TransactionNotFoundError,
    TransactionNotDraftError,
    TransactionOwnedByInvoiceError,
    TransactionOwnedByMigrationError,
    TransactionService,
    TransactionServiceError,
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


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The book a transaction request acts on (Contract F19).

    An explicit ``entity_id`` wins; an omitted one resolves the single active
    company. Several active companies is a 409 — the caller must say which
    book — never an unscoped read/write that can reach another company's row.
    """
    try:
        return await resolve_required_entity_scope(db, entity_id)
    except (AmbiguousEntityError, NoActiveEntityError) as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc


async def _require_scoped_transaction(
    db: AsyncSession,
    transaction_id: uuid.UUID,
    entity_id: Optional[uuid.UUID],
) -> None:
    """Refuse a write addressed to another company's transaction as a 404.

    Only a resolved (non-NULL) scope needs the pre-read: the legacy book has
    no other company's rows to disclose. A row outside the scope answers 404,
    the same as a missing id — never a 403 that confirms it exists.
    """
    if entity_id is None:
        return
    transaction = await TransactionService.get_transaction(
        db, transaction_id, entity_id=entity_id
    )
    if transaction is None:
        raise HTTPException(
            status_code=404,
            detail=f"Transaction '{transaction_id}' not found",
        )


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
    scope = await _resolve_scope(db, entity_id)
    try:
        transaction = await TransactionService.create_transaction(
            db, data, entity_id=scope
        )
        return TransactionService._transaction_to_response(transaction)
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except UnbalancedTransactionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    # The base class last: a refusal like a currency mismatch against the
    # entity raises ``TransactionServiceError(422)`` itself, not a subclass,
    # and without this catch it escapes the route as a 500.
    except TransactionServiceError as exc:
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
        scope = await _resolve_scope(db, entity_id)
        await _require_scoped_transaction(db, transaction_id, scope)
        await ensure_approved(db, transaction_id, current_user.id)
        transaction = await TransactionService.post_transaction(
            db, transaction_id, entity_id=scope
        )
        return TransactionService._transaction_to_response(transaction)
    except CounterpartyRequiredError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "counterparty_required",
                "transaction_id": str(exc.transaction_id),
                "suggestion": exc.suggestion,
                "message": str(exc),
            },
        )
    except DuplicateDocumentError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "duplicate_document",
                "transaction_id": str(exc.existing_id),
                "message": str(exc),
            },
        )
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
    except TransactionOwnedByInvoiceError as exc:
        # F55: an invoice's journal is posted by the invoice flow, never by
        # the generic posting route.
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "transaction_owned_by_invoice",
                "invoice_id": str(exc.invoice_id),
                "message": exc.message,
            },
        )
    except TransactionOwnedByMigrationError as exc:
        # A cutover batch owns its journals; only rollback may reverse them.
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "transaction_owned_by_migration",
                "migration_batch_id": str(exc.migration_batch_id),
                "message": exc.message,
            },
        )
    except TransactionServiceError as exc:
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book is read. A scoped listing returns only "
            "that company's rows; omitted keeps the legacy unscoped read."
        ),
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> TransactionListResponse:
    """List transactions, optionally filtered by status, date range, or contact."""
    scope = await _resolve_scope(db, entity_id)
    transactions, total = await TransactionService.list_transactions(
        db,
        status=status_filter,
        date_from=date_from,
        date_to=date_to,
        contact_id=contact_id,
        entity_id=scope,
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book is read. A row belonging to another "
            "company answers 404 — the id is not confirmed across books."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> TransactionResponse:
    """Return a single transaction with its postings and account details."""
    scope = await _resolve_scope(db, entity_id)
    transaction = await TransactionService.get_transaction(
        db, transaction_id, entity_id=scope
    )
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
        None, description="Entity scope; a row in another book answers 404"
    ),
    current_user: User = Depends(require_role("owner", "admin", "accountant")),
    db: AsyncSession = Depends(get_db),
) -> TransactionResponse:
    """Reverse a Posted transaction — creates a compensating entry and marks original as reversed.

    A reversal is a new journal entry, so it is an accountant action
    (owner/admin/accountant) and it goes through the same approval gate as
    every other posting — the original was posted under it, and reversing it
    must not be a quieter second door. The row is loaded with the request's
    entity scope first: a transaction in another company's book is a 404,
    never a 403 that confirms the id exists.
    """
    try:
        scope = await _resolve_scope(db, entity_id)
        original = await TransactionService.get_transaction(
            db, transaction_id, entity_id=scope
        )
        if original is None:
            raise TransactionNotFoundError(transaction_id)
        await ensure_approved(db, transaction_id, current_user.id)
        reversing = await TransactionService.reverse_transaction(
            db, transaction_id, entity_id=scope
        )
        return TransactionService._transaction_to_response(reversing)
    except TransactionNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TransactionNotDraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ApprovalRequiredError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "approval_required",
                "approval_id": str(exc.approval_id),
                "message": str(exc),
            },
        )
    except CounterpartyRequiredError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "counterparty_required",
                "transaction_id": str(exc.transaction_id),
                "suggestion": exc.suggestion,
                "message": str(exc),
            },
        )
    except DuplicateDocumentError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": "duplicate_document",
                "transaction_id": str(exc.existing_id),
                "message": str(exc),
            },
        )
    except TransactionServiceError as exc:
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book is read; a row in another company's "
            "book answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Return the full audit trail for a transaction (creation, posting, any reversals)."""
    scope = await _resolve_scope(db, entity_id)
    transaction = await TransactionService.get_transaction(
        db, transaction_id, entity_id=scope
    )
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
        entity_id=await _resolve_scope(db, entity_id),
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


# ---------------------------------------------------------------------------
# PATCH /{transaction_id}/counterparty — stamp or repair a counterparty
# ---------------------------------------------------------------------------
# A purchase or a sale always has one, but historically the capture path
# treated it as optional and left it blank. This is the repair: it works on
# posted as well as draft rows, because the omission is a record-keeping gap,
# not a posting decision. The old value is logged so the change is traceable.

def infer_counterparty_type(transaction: Any) -> str:
    """Which side of the business is this? Revenue on the row means a customer.

    The type only matters when the contact is NEW — an existing name keeps the
    type it was created with — but guessing wrong puts a customer in the
    supplier list. Revenue is the one unambiguous signal; everything else
    that reaches this code is money out.
    """
    categories = {
        (posting.account.category if posting.account is not None else None)
        for posting in (transaction.postings or [])
    }
    return "customer" if "Revenue" in categories else "supplier"


class CounterpartyUpdate(BaseModel):
    """The counterparty to stamp on the transaction."""

    contact: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description=(
            "Supplier or customer name, or 'cash' for a private seller / "
            "cash purchase (resolves to the single 'Cash' contact)"
        ),
    )
    type: Optional[str] = Field(
        default=None,
        description=(
            "customer|supplier|other. Omit to infer it: a transaction with a "
            "Revenue posting is a customer, anything else a supplier."
        ),
    )


@router.patch(
    "/api/v1/transactions/{transaction_id}/counterparty",
    summary="Set or correct the counterparty on a transaction",
    responses={
        404: {"description": "Transaction not found"},
        422: {"description": "No counterparty given"},
    },
)
async def set_counterparty(
    transaction_id: uuid.UUID,
    data: CounterpartyUpdate,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose transaction is repaired. A row in another "
            "company's book answers 404."
        ),
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Attach a counterparty to an existing transaction.

    ``contact`` is a name (resolved, created if new) or ``cash``. Recording
    it after the fact is deliberate: half the live ledger predates the rule
    that made it mandatory, and an auditable blank-to-named change beats an
    unauditable blank.
    """
    from src.services.contact_service import ContactServiceError, resolve_counterparty
    from src.services.instrument import log_event

    scope = await _resolve_scope(db, entity_id)
    transaction = await TransactionService.get_transaction(
        db, transaction_id, entity_id=scope
    )
    if transaction is None:
        raise HTTPException(status_code=404, detail="Transaction not found")

    contact_type = (data.type or "").strip().lower()
    if contact_type and contact_type not in ("customer", "supplier", "both", "other"):
        raise HTTPException(
            status_code=422,
            detail="type must be customer, supplier, both or other",
        )
    if not contact_type:
        contact_type = infer_counterparty_type(transaction)

    try:
        contact, created = await resolve_counterparty(
            db,
            data.contact,
            default_type=contact_type,
            entity_id=transaction.entity_id,
        )
    except ContactServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    previous = str(transaction.contact_id) if transaction.contact_id else None
    transaction.contact_id = contact.id
    await db.commit()
    await db.refresh(transaction)

    log_event(
        module="transactions",
        function="set_counterparty",
        event="counterparty_set",
        state_snapshot={
            "transaction_id": str(transaction_id),
            "previous_contact_id": previous,
            "contact_id": str(contact.id),
            "created": created,
            "by": str(current_user.id),
        },
        contract="F45-counterparty",
        contract_held=True,
    )

    return JSONResponse(
        {
            "id": str(transaction.id),
            "contact_id": str(contact.id),
            "contact_name": contact.name,
            "created": created,
            "previous_contact_id": previous,
        }
    )
