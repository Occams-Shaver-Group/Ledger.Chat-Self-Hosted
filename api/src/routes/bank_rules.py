"""FastAPI router for Bank Rules Engine endpoints.

Kolega BR-1: a bank rule belongs to one company's book. Before this the rules
table had no company column at all, so a rule written for one company
categorized every company's imported statement. Every rule now carries an
``entity_id`` (migration 056), the CRUD routes scope by the caller's resolved
company, and application only ever runs the rules of the bank account's own
company.
"""

from __future__ import annotations

import logging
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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.models.bank_account import BankAccount, BankTransaction
from src.models.entity import Entity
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

logger = logging.getLogger(__name__)


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The company whose rules this request may touch (Kolega BR-1).

    An explicit id must name an ACTIVE company (404). Omitted resolves the
    single active company (409 when several are active). Companies that exist
    but are all inactive is a 409 — an unattributed rule set is nobody's.
    A store that cannot answer is a 503. ``None`` is the legacy deployment
    with no company rows.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.services.entity_service import (
        AmbiguousEntityError,
        EntityNotFoundError,
        require_active_entity,
        resolve_entity_scope,
    )

    if entity_id is not None:
        try:
            await require_active_entity(db, entity_id)
        except EntityNotFoundError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        except Exception as exc:  # noqa: BLE001 — fail closed
            logger.exception("Bank rule entity lookup failed")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped bank-rule request"
                ),
            ) from exc
        return entity_id

    try:
        scope = await resolve_entity_scope(db)
    except AmbiguousEntityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except Exception as exc:  # noqa: BLE001 — fail closed
        logger.exception("Bank rule entity scope failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "Entity scope could not be resolved; refusing an unscoped "
                "bank-rule request"
            ),
        ) from exc

    if scope is None:
        try:
            rows = (await db.execute(select(Entity.id).limit(1))).scalars().all()
        except (ProgrammingError, OperationalError):
            return None
        except Exception as exc:  # noqa: BLE001 — fail closed
            logger.exception("Bank rule entity probe failed")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped bank-rule request"
                ),
            ) from exc
        if rows:
            raise HTTPException(
                status_code=409,
                detail=(
                    "No active entity — every company is inactive; an "
                    "explicit active entity_id is required"
                ),
            )
    return scope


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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book the rule belongs to (Kolega BR-1); "
            "omitted resolves the single active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> BankRuleResponse:
    """Create a new bank rule for auto-categorization, in the caller's book."""
    scope = await _resolve_scope(db, entity_id)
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose rules are listed (Kolega BR-1); omitted "
            "resolves the single active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> list[BankRuleResponse]:
    """List the caller's company's bank rules ordered by priority."""
    scope = await _resolve_scope(db, entity_id)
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose rule is updated (Kolega BR-1); another "
            "company's rule answers 404"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> BankRuleResponse:
    """Update an existing bank rule (partial update) in the caller's book."""
    scope = await _resolve_scope(db, entity_id)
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose rule is deleted (Kolega BR-1); another "
            "company's rule answers 404"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a bank rule by ID, scoped to the caller's company."""
    scope = await _resolve_scope(db, entity_id)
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
    db: AsyncSession = Depends(get_db),
) -> BankRuleApplyResponse:
    """Apply all active rules to uncategorized transactions for a bank account.

    Kolega BR-1: the account must be in the caller's company, and only that
    company's rules are applied.
    """
    scope = await _resolve_scope(db, None)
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
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Apply matching rules to a single bank transaction.

    Kolega BR-1: the transaction's bank account must be in the caller's
    company; only that company's rules are considered.
    """
    scope = await _resolve_scope(db, None)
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
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book the defaults are loaded into (BR-1); "
            "omitted resolves the single active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> BankRuleLoadDefaultsResponse:
    """Load 50+ pre-built categorization rules into the caller's book."""
    scope = await _resolve_scope(db, entity_id)
    try:
        return await BankRuleService.load_default_rules(db, entity_id=scope)
    except BankRuleServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
