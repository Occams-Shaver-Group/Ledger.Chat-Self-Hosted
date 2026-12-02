"""REST routes for the tax returns — Contract F63-4b, section E.

Three endpoints under ``/api/v1/tax``, all authenticated (nothing here is
public — these are a company's sales figures):

* ``GET /sales-tax-return`` — US: collected tax by jurisdiction.
* ``POST /sales-tax-return/remit`` — draft the settlement entry (never posts).
* ``GET /vat-summary`` — VAT: output tax by rate, net of input tax.

The routes are thin: resolve the entity the way every entity-scoped route
does (explicit id → it; single active → it; ambiguous → 409; none → 409),
then hand to :class:`TaxReturnService`, whose refusals carry their own
status codes.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.entity import Entity
from src.models.user import User
from src.services.entity_service import (
    AmbiguousEntityError,
    EntityNotFoundError,
    get_active_entity,
    require_active_entity,
)
from src.services.tax_return_service import (
    TaxReturnService,
    TaxReturnServiceError,
)
from src.validators.tax_return import (
    SalesTaxRemitRequest,
    SalesTaxRemitResponse,
    SalesTaxReturnResponse,
    VatSummaryResponse,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/tax", tags=["Tax returns"], route_class=PermissionRoute)


async def _resolve_entity(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Entity:
    """The entity a return is about; never a silent default.

    An explicit id must exist and be active (404); with none, exactly one
    active entity is required — zero or several is a 409 naming the choice
    the caller must make. This is the F19 rule every scoped route follows.
    """
    try:
        if entity_id is not None:
            return await require_active_entity(db, entity_id)
        entity = await get_active_entity(db)
    except AmbiguousEntityError as exc:
        raise HTTPException(status_code=409, detail=exc.message) from exc
    except EntityNotFoundError as exc:
        raise HTTPException(status_code=404, detail=exc.message) from exc
    if entity is None:
        raise HTTPException(
            status_code=409,
            detail="No active entity to report on; pass entity_id",
        )
    return entity


# ---------------------------------------------------------------------------
# GET /sales-tax-return — the US return
# ---------------------------------------------------------------------------


@router.get(
    "/sales-tax-return",
    response_model=SalesTaxReturnResponse,
    summary="Collected sales tax by jurisdiction for a period",
    status_code=status.HTTP_200_OK,
    responses={
        409: {"description": "Entity is not a sales_tax entity, or is ambiguous"},
        422: {"description": "Missing or reversed period"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="tax", access="read")
async def sales_tax_return_route(
    period_start: date = Query(..., description="First day of the period (inclusive)"),
    period_end: date = Query(..., description="Last day of the period (inclusive)"),
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity to report on; defaults to the single active one"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SalesTaxReturnResponse:
    """What a ``sales_tax`` entity collected, by jurisdiction.

    Rows come from the entity's ACTIVE registrations, so a state that was
    registered but sold nothing shows a zero row; exempt lines share one nil
    row. A VAT entity is a 409, not an empty return.
    """
    entity = await _resolve_entity(db, entity_id)
    try:
        return await TaxReturnService.sales_tax_return(
            db,
            entity=entity,
            period_start=period_start,
            period_end=period_end,
        )
    except TaxReturnServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


# ---------------------------------------------------------------------------
# POST /sales-tax-return/remit — the draft entry
# ---------------------------------------------------------------------------


@router.post(
    "/sales-tax-return/remit",
    response_model=SalesTaxRemitResponse,
    summary="Draft the journal entry that settles a sales-tax return",
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {"description": "Entity is not a sales_tax entity, or is ambiguous"},
        422: {"description": "Reversed period, nothing to remit, or a bad bank account"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="tax", access="write")
async def sales_tax_remit_route(
    data: SalesTaxRemitRequest,
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity remitting; defaults to the single active one"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SalesTaxRemitResponse:
    """Draft DR the liability account / CR the bank account for the total.

    The return is recomputed server-side; a client total is never trusted.
    The result is a DRAFT transaction — approving it remains a human step in
    the existing transaction flow.
    """
    entity = await _resolve_entity(db, entity_id)
    try:
        return await TaxReturnService.create_remittance(
            db,
            entity=entity,
            period_start=data.period_start,
            period_end=data.period_end,
            bank_account_id=data.bank_account_id,
        )
    except TaxReturnServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc


# ---------------------------------------------------------------------------
# GET /vat-summary — the EU/generic VAT summary
# ---------------------------------------------------------------------------


@router.get(
    "/vat-summary",
    response_model=VatSummaryResponse,
    summary="Output tax by rate and recoverable input tax for a period",
    status_code=status.HTTP_200_OK,
    responses={
        409: {"description": "Entity is not a vat entity, or is ambiguous"},
        422: {"description": "Missing or reversed period, or an unreadable rate"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="tax", access="read")
async def vat_summary_route(
    period_start: date = Query(..., description="First day of the period (inclusive)"),
    period_end: date = Query(..., description="Last day of the period (inclusive)"),
    entity_id: Optional[uuid.UUID] = Query(
        None, description="Entity to summarise; defaults to the single active one"
    ),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> VatSummaryResponse:
    """A summary, not a filing: the UK 9-box return stays in ``vat_service``.

    GB is a valid caller — it is a VAT entity. ``net_payable`` may be
    negative, which is a repayment position stated rather than clamped.
    """
    entity = await _resolve_entity(db, entity_id)
    try:
        return await TaxReturnService.vat_summary(
            db,
            entity=entity,
            period_start=period_start,
            period_end=period_end,
        )
    except TaxReturnServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
