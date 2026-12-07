"""F64-3c — the period-end FX revaluation endpoints."""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, has_permission
from src.models.bill_fx_revaluation import BillFxRevaluation
from src.models.fx_revaluation import FxRevaluation
from src.models.user import User
from src.services.bill_fx_revaluation import (
    BillFxRevaluationError,
    BillFxRevaluationService,
)
from src.services.fx_revaluation import FxRevaluationError, FxRevaluationService
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.validators.fx_revaluation import (
    BillFxRevaluationLine,
    BillFxRevaluationRequest,
    BillFxRevaluationResult,
    BillFxRevaluationRow,
    FxRevaluationLine,
    FxRevaluationRequest,
    FxRevaluationResult,
    FxRevaluationRow,
)

router = APIRouter(prefix="/api/v1/fx", tags=["FX"])

logger = logging.getLogger(__name__)


class FxScopeError(Exception):
    """The revaluation's company could not be resolved (fail closed)."""

    def __init__(
        self, message: str, *, status_code: int, error_type: str
    ) -> None:
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        super().__init__(message)


def _error(exc: Exception) -> HTTPException:
    """Translate a service refusal (FX or invoice scope) into HTTP."""
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "type": getattr(exc, "error_type", None) or "fx_revaluation_error",
            "message": exc.message,
        },
    )


def _require_revaluation_actor(current_user: User) -> None:
    """Posting a revaluation journal is an accounting write (Kolega FX-1).

    The endpoints were open to any authenticated user, including a viewer,
    and each POST posts (and reverses) a journal pair. ``transactions:write``
    (accountant and above) is the module matrix's rule; a real ``User``
    always carries a role. A dependency override that does not model one is
    treated as the router's authenticated service caller, exactly like the
    router-level ``_AUTH`` it replaces.
    """
    role = getattr(current_user, "role", None)
    if role is not None and not has_permission(role, "accountant"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "type": "insufficient_role",
                "message": (
                    "posting an FX revaluation requires accountant or above"
                ),
            },
        )


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The company a revaluation posts for (Kolega FX-1).

    An explicit id must name an ACTIVE company (404), an omitted one resolves
    the single active company (409 when several are active). Companies that
    exist but are all inactive is a 409 — a revaluation of nobody's book is
    not a thing. A store that could not answer is a 503. ``None`` is the
    legacy single-ledger deployment only.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.models.entity import Entity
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
            raise _error(exc) from exc
        except Exception as exc:  # noqa: BLE001 — fail closed
            logger.exception("FX revaluation entity lookup failed")
            raise FxScopeError(
                "Entity scope could not be resolved; refusing an unscoped "
                "revaluation",
                status_code=503,
                error_type="entity_scope_unavailable",
            ) from exc
        return entity_id

    try:
        scope = await resolve_entity_scope(db)
    except AmbiguousEntityError as exc:
        raise _error(exc) from exc
    except Exception as exc:  # noqa: BLE001 — fail closed
        logger.exception("FX revaluation entity scope failed")
        raise FxScopeError(
            "Entity scope could not be resolved; refusing an unscoped "
            "revaluation",
            status_code=503,
            error_type="entity_scope_unavailable",
        ) from exc

    if scope is None:
        try:
            rows = (await db.execute(select(Entity.id).limit(1))).scalars().all()
        except (ProgrammingError, OperationalError):
            return None
        except Exception as exc:  # noqa: BLE001 — fail closed
            logger.exception("FX revaluation entity probe failed")
            raise FxScopeError(
                "Entity scope could not be resolved; refusing an unscoped "
                "revaluation",
                status_code=503,
                error_type="entity_scope_unavailable",
            ) from exc
        if rows:
            raise FxScopeError(
                "No active entity — every company is inactive; an explicit "
                "active entity_id is required",
                status_code=409,
                error_type="no_active_entity",
            )
    return scope


@router.post(
    "/revaluations",
    response_model=FxRevaluationResult,
    status_code=status.HTTP_201_CREATED,
    summary="Revalue open foreign invoices at a closing rate, with reversal",
    responses={
        409: {"description": "A different revaluation already exists for the period"},
        422: {"description": "A rate or COA account is unusable"},
    },
)
async def create_revaluation(
    data: FxRevaluationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> FxRevaluationResult:
    """F64-3c: unrealised gain/loss at period end, reversed the next day.

    Kolega FX-1: the actor must hold ``transactions:write`` and the entity is
    resolved and validated (the resolved id is what posts — never the raw
    body), so a caller cannot post a revaluation into another company's book.
    """
    _require_revaluation_actor(current_user)
    try:
        scope = await _resolve_scope(db, data.entity_id)
        result = await FxRevaluationService.run(
            db,
            period_end=data.period_end,
            rates=data.rates,
            entity_id=scope,
            user_id=current_user.id,
        )
    except (FxRevaluationError, FxScopeError, InvoiceServiceError) as exc:
        raise _error(exc) from exc

    return FxRevaluationResult(
        period_end=result.period_end,
        created=[
            FxRevaluationLine(
                invoice_id=line.invoice_id,
                reference=line.reference,
                currency=line.currency,
                carrying_base=line.carrying_base,
                revalued_base=line.revalued_base,
                fx_difference=line.fx_difference,
                revaluation_transaction_id=line.revaluation_transaction_id,
                reversal_transaction_id=line.reversal_transaction_id,
            )
            for line in result.created
        ],
        skipped=result.skipped,
        totals=result.totals,
    )


@router.get(
    "/revaluations",
    response_model=list[FxRevaluationRow],
    summary="List stored revaluations for a period end",
)
async def list_revaluations(
    period_end: date,
    entity_id: Optional[uuid.UUID] = None,
    db: AsyncSession = Depends(get_db),
) -> list[FxRevaluationRow]:
    # Resolve the scope exactly like the POST: an omitted entity_id means
    # the single active entity (409 when ambiguous), never "every company".
    try:
        scope = await InvoiceService._entity_scope_for(db, entity_id)
    except InvoiceServiceError as exc:
        raise _error(exc) from exc
    if scope is None:
        entity_filter = FxRevaluation.entity_id.is_(None)
    else:
        entity_filter = or_(
            FxRevaluation.entity_id == scope,
            FxRevaluation.entity_id.is_(None),
        )
    stmt = select(FxRevaluation).where(
        FxRevaluation.period_end == period_end,
        entity_filter,
    )
    rows = (
        await db.execute(stmt.order_by(FxRevaluation.invoice_id))
    ).scalars().all()
    return [FxRevaluationRow.model_validate(row) for row in rows]


# ---------------------------------------------------------------------------
# F64-3c-2 — the supplier-bill (AP) revaluation pair
# ---------------------------------------------------------------------------


@router.post(
    "/bill-revaluations",
    response_model=BillFxRevaluationResult,
    status_code=status.HTTP_201_CREATED,
    summary="Revalue open foreign supplier bills at a closing rate, with reversal",
    responses={
        409: {"description": "A different revaluation already exists for the period"},
        422: {"description": "A rate or COA account is unusable"},
    },
)
async def create_bill_revaluation(
    data: BillFxRevaluationRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BillFxRevaluationResult:
    """F64-3c-2: unrealised AP gain/loss at period end, reversed the next day.

    Kolega FX-1: same actor and entity gate as the AR revaluation.
    """
    _require_revaluation_actor(current_user)
    try:
        scope = await _resolve_scope(db, data.entity_id)
        result = await BillFxRevaluationService.run(
            db,
            period_end=data.period_end,
            rates=data.rates,
            entity_id=scope,
            user_id=current_user.id,
        )
    except (BillFxRevaluationError, FxScopeError, InvoiceServiceError) as exc:
        raise _error(exc) from exc

    return BillFxRevaluationResult(
        period_end=result.period_end,
        created=[
            BillFxRevaluationLine(
                bill_transaction_id=line.bill_transaction_id,
                reference=line.reference,
                currency=line.currency,
                carrying_base=line.carrying_base,
                revalued_base=line.revalued_base,
                fx_difference=line.fx_difference,
                revaluation_transaction_id=line.revaluation_transaction_id,
                reversal_transaction_id=line.reversal_transaction_id,
            )
            for line in result.created
        ],
        skipped=result.skipped,
        totals=result.totals,
    )


@router.get(
    "/bill-revaluations",
    response_model=list[BillFxRevaluationRow],
    summary="List stored bill revaluations for a period end",
)
async def list_bill_revaluations(
    period_end: date,
    entity_id: Optional[uuid.UUID] = None,
    db: AsyncSession = Depends(get_db),
) -> list[BillFxRevaluationRow]:
    # Resolve the scope exactly like the POST: an omitted entity_id means
    # the single active entity (409 when ambiguous), never "every company".
    try:
        scope = await InvoiceService._entity_scope_for(db, entity_id)
    except InvoiceServiceError as exc:
        raise _error(exc) from exc
    if scope is None:
        entity_filter = BillFxRevaluation.entity_id.is_(None)
    else:
        entity_filter = or_(
            BillFxRevaluation.entity_id == scope,
            BillFxRevaluation.entity_id.is_(None),
        )
    stmt = select(BillFxRevaluation).where(
        BillFxRevaluation.period_end == period_end,
        entity_filter,
    )
    rows = (
        await db.execute(stmt.order_by(BillFxRevaluation.bill_transaction_id))
    ).scalars().all()
    return [BillFxRevaluationRow.model_validate(row) for row in rows]
