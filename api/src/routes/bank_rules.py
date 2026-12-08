"""FastAPI router for Bank Rules Engine endpoints.

Kolega BR-1: a bank rule belongs to one company's book. Before this the rules
table had no company column at all, so a rule written for one company
categorized every company's imported statement. Every rule now carries an
``entity_id`` (migration 056), the CRUD routes scope by the caller's resolved
company, and application only ever runs the rules of the bank account's own
company.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.models.bank_account import BankAccount, BankTransaction
from src.routes._entity_scope import (
    entity_scope,
    resolve_scope as _resolve_shared_scope,
)
from src.services.bank_rule_service import (
    BankRuleNotFoundError,
    BankRuleService,
    BankRuleServiceError,
)
from src.validators.bank_rule import (
    BankRuleApplyResponse,
    BankRuleCreate,
    BankRuleLoadDefaultsResponse,
    BankRuleResponse,
    BankRuleUpdate,
)

router = APIRouter(prefix="/api/v1/bank/rules", tags=["Bank Rules Engine"])


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
    request=None,
) -> Optional[uuid.UUID]:
    """The company whose rules this request may touch (Kolega BR-1).

    Thin compatibility wrapper over the SHARED resolver every other
    entity-scoped router uses (``src.routes._entity_scope``): an explicit id
    must name an ACTIVE company (404), an omitted one resolves the single
    active company (409 when several are active or every company is
    inactive), and ``X-Entity-Id`` is honoured when a request is supplied.
    ``None`` is the legacy deployment with no company rows — never "every
    company".
    """
    return await _resolve_shared_scope(db, entity_id, request)


async def _require_account_in_scope(
    db: AsyncSession,
    bank_account_id: uuid.UUID,
    scope: Optional[uuid.UUID],
) -> None:
    """Refuse to apply rules to another company's bank account (BR-1).

    ``None`` scope is the legacy deployment; a NULL-owned (legacy) account is
    never provably another company's and stays allowed.
    """
    account = await db.get(BankAccount, bank_account_id)
    if account is None:
        raise HTTPException(
            status_code=404,
            detail=f"Bank account '{bank_account_id}' not found",
        )
    account_entity = getattr(account, "entity_id", None)
    # NULL is the legacy book, not a shared account: the owner must be
    # exactly the caller's resolved scope (Kolega BR-1).
    if account_entity != scope:
        raise HTTPException(
            status_code=404,
            detail=f"Bank account '{bank_account_id}' not found",
        )


# ---------------------------------------------------------------------------
# POST / — Create a new bank rule
# ---------------------------------------------------------------------------


@router.post(
    "/",
    response_model=BankRuleResponse,
    summary="Create a new bank rule",
    status_code=status.HTTP_201_CREATED,
    responses={409: {"description": "The caller's company cannot be resolved"}},
)
async def create_rule(
    data: BankRuleCreate,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankRuleResponse:
    """Create a new bank rule for auto-categorization, in the caller's book.

    The book is the SHARED resolved scope (query id, ``X-Entity-Id`` or the
    single active company) — never an arbitrary id passed straight to the
    service.  A body cannot name a company (``BankRuleCreate`` has no such
    field).
    """
    return await BankRuleService.create_rule(db, data, entity_id=scope)


# ---------------------------------------------------------------------------
# GET / — List bank rules
# ---------------------------------------------------------------------------


@router.get(
    "/",
    response_model=list[BankRuleResponse],
    summary="List bank rules",
    status_code=status.HTTP_200_OK,
    responses={409: {"description": "The caller's company cannot be resolved"}},
)
async def list_rules(
    include_inactive: bool = Query(
        False,
        description="Include inactive rules",
    ),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> list[BankRuleResponse]:
    """List the caller's company's bank rules ordered by priority.

    Listing is scoped by the shared resolved scope and nothing else: a raw
    ``entity_id`` is not an authority of its own, and the legacy NULL book
    lists only NULL-scoped rules (never every company's).
    """
    return await BankRuleService.list_rules(
        db, include_inactive=include_inactive, entity_id=scope
    )


# ---------------------------------------------------------------------------
# PATCH /{rule_id} — Update a bank rule
# ---------------------------------------------------------------------------


@router.patch(
    "/{rule_id}",
    response_model=BankRuleResponse,
    summary="Update a bank rule",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Bank rule not found"}},
)
async def update_rule(
    rule_id: uuid.UUID,
    data: BankRuleUpdate,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankRuleResponse:
    """Update an existing bank rule (partial update) in the caller's book.

    The rule must belong to exactly the resolved scope; another company's
    rule answers 404, exactly like a missing one.
    """
    try:
        return await BankRuleService.update_rule(
            db, rule_id, data, entity_id=scope
        )
    except BankRuleNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# DELETE /{rule_id} — Delete a bank rule
# ---------------------------------------------------------------------------


@router.delete(
    "/{rule_id}",
    summary="Delete a bank rule",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Bank rule not found"}},
)
async def delete_rule(
    rule_id: uuid.UUID,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a bank rule by ID, scoped to exactly the caller's company."""
    try:
        await BankRuleService.delete_rule(db, rule_id, entity_id=scope)
    except BankRuleNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /apply — Apply rules to all pending transactions
# ---------------------------------------------------------------------------


class ApplyRulesRequest(BaseModel):
    """Request body for applying rules to pending transactions."""

    bank_account_id: uuid.UUID = Field(
        ...,
        description="Bank account UUID to apply rules to",
    )


@router.post(
    "/apply",
    response_model=BankRuleApplyResponse,
    summary="Apply rules to all pending transactions",
    status_code=status.HTTP_200_OK,
)
async def apply_rules_to_pending(
    data: ApplyRulesRequest,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankRuleApplyResponse:
    """Apply all active rules to uncategorized transactions for a bank account.

    Kolega BR-1: the account must belong to exactly the resolved company and
    only that company's rules are applied.  The service bounds the batch
    (rules × transactions, failed patterns and wall clock).
    """
    await _require_account_in_scope(db, data.bank_account_id, scope)
    return await BankRuleService.apply_all_pending(db, data.bank_account_id)


# ---------------------------------------------------------------------------
# POST /apply/{transaction_id} — Apply rules to a specific transaction
# ---------------------------------------------------------------------------


@router.post(
    "/apply/{transaction_id}",
    response_model=dict,
    summary="Apply rules to a specific transaction",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Bank transaction not found"}},
)
async def apply_rules_to_transaction(
    transaction_id: uuid.UUID,
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Apply matching rules to a single bank transaction.

    Kolega BR-1: the transaction's bank account must belong to exactly the
    resolved company; only that company's rules are considered.
    """
    tx = await db.get(BankTransaction, transaction_id)
    if tx is None:
        raise HTTPException(
            status_code=404,
            detail=f"Bank transaction '{transaction_id}' not found",
        )
    await _require_account_in_scope(db, tx.bank_account_id, scope)
    try:
        result = await BankRuleService.apply_rules(db, transaction_id)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail=f"Bank transaction '{transaction_id}' not found",
            )
        return result.model_dump()
    except BankRuleServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /load-defaults — Load pre-built rules from JSON template
# ---------------------------------------------------------------------------


@router.post(
    "/load-defaults",
    response_model=BankRuleLoadDefaultsResponse,
    summary="Load pre-built default rules",
    status_code=status.HTTP_200_OK,
)
async def load_default_rules(
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> BankRuleLoadDefaultsResponse:
    """Load 50+ pre-built categorization rules into the caller's book."""
    try:
        return await BankRuleService.load_default_rules(db, entity_id=scope)
    except BankRuleServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
