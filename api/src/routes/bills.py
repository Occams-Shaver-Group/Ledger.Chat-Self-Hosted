"""F64-3b-2 — supplier-bill settlement routes.

A bill has no table of its own: it is a posted transaction, so the route is
addressed by that transaction id. The settlement itself is a stored
allocation plus the base-currency payment journal it created.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.bill_settlement import (
    BillSettlementError,
    BillSettlementService,
)
from src.validators.transaction import BillSettle, BillSettlementResponse
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/bills", tags=["Bills"], route_class=PermissionRoute)


def _bill_error(exc: BillSettlementError) -> HTTPException:
    """A refusal that names the rule, in the invoice route's error shape."""
    return HTTPException(
        status_code=exc.status_code,
        detail={
            "type": exc.error_type,
            "code": exc.error_type,
            "message": exc.message,
        },
    )


@router.post(
    "/{bill_id}/settle",
    response_model=BillSettlementResponse,
    summary="Settle a foreign supplier bill and post the realised difference",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "No transaction with that id"},
        409: {"description": "The bill is already settled"},
        422: {"description": "Not a bill, not foreign, or a COA account is missing"},
    },
)
@isolated(auth="authenticated", scope="entity:required", module="bills", access="write")
async def settle_bill(
    bill_id: uuid.UUID,
    data: BillSettle,
    db: AsyncSession = Depends(get_db),
) -> BillSettlementResponse:
    """F64-3b-2: full settlement at the cash the bank actually paid."""
    try:
        return await BillSettlementService.settle_bill(db, bill_id, data)
    except BillSettlementError as exc:
        raise _bill_error(exc) from exc


@router.get(
    "/{bill_id}/settlement",
    response_model=BillSettlementResponse,
    summary="Read the stored bill settlement and realised difference",
    responses={404: {"description": "The bill has no settlement"}},
)
@isolated(auth="authenticated", scope="entity:required", module="bills", access="read")
async def get_settlement(
    bill_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> BillSettlementResponse:
    settlement = await BillSettlementService.get_settlement(db, bill_id)
    if settlement is None:
        raise HTTPException(
            status_code=404, detail="This bill has no settlement."
        )
    return settlement
