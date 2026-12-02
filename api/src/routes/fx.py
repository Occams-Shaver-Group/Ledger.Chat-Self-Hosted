"""F64-3c — the period-end FX revaluation endpoints."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.models.bill_fx_revaluation import BillFxRevaluation
from src.models.fx_revaluation import FxRevaluation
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
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/fx", tags=["FX"], route_class=PermissionRoute)


def _error(exc: Exception) -> HTTPException:
    """Translate a service refusal (FX or invoice scope) into HTTP."""
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "type": getattr(exc, "error_type", None) or "fx_revaluation_error",
            "message": exc.message,
        },
    )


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
@isolated(auth="authenticated", scope="entity:required", module="fx", access="write")
async def create_revaluation(
    data: FxRevaluationRequest,
    db: AsyncSession = Depends(get_db),
) -> FxRevaluationResult:
    """F64-3c: unrealised gain/loss at period end, reversed the next day."""
    try:
        result = await FxRevaluationService.run(
            db,
            period_end=data.period_end,
            rates=data.rates,
            entity_id=data.entity_id,
        )
    except (FxRevaluationError, InvoiceServiceError) as exc:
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
@isolated(auth="authenticated", scope="entity:required", module="fx", access="read")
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
@isolated(auth="authenticated", scope="entity:required", module="fx", access="write")
async def create_bill_revaluation(
    data: BillFxRevaluationRequest,
    db: AsyncSession = Depends(get_db),
) -> BillFxRevaluationResult:
    """F64-3c-2: unrealised AP gain/loss at period end, reversed the next day."""
    try:
        result = await BillFxRevaluationService.run(
            db,
            period_end=data.period_end,
            rates=data.rates,
            entity_id=data.entity_id,
        )
    except (BillFxRevaluationError, InvoiceServiceError) as exc:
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
@isolated(auth="authenticated", scope="entity:required", module="fx", access="read")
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
