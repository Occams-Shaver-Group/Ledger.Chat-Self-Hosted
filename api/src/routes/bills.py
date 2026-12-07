"""F64-3b-2 — supplier-bill settlement routes.

A bill has no table of its own: it is a posted transaction, so the route is
addressed by that transaction id. The settlement itself is a stored
allocation plus the base-currency payment journal it created.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.bill_settlement import (
    BillSettlementError,
    BillSettlementService,
)
from src.services.entity_service import (
    AmbiguousEntityError,
    NoActiveEntityError,
    resolve_required_entity_scope,
)
from src.validators.transaction import BillSettle, BillSettlementResponse

router = APIRouter(prefix="/api/v1/bills", tags=["Bills"])

_ALLOWED_BILL_ROLES = frozenset({"owner", "admin", "accountant"})


async def _require_bill_settler(
    current_user: User = Depends(get_current_user),
) -> User:
    """Bill settlement posts a payment journal: accountant/owner/admin only.

    A real ``User`` row always carries ``role`` (NOT NULL); a session double
    that does not model it is left to the module-permission layer instead of
    crashing the dependency. A present, non-accounting role is refused.
    """
    role = getattr(current_user, "role", None)
    if isinstance(role, str) and role not in _ALLOWED_BILL_ROLES:
        raise HTTPException(
            status_code=403,
            detail=(
                "Insufficient permissions: settling a bill requires one of "
                "('owner', 'admin', 'accountant')"
            ),
        )
    return current_user


async def _resolve_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[uuid.UUID]:
    """The company a bill request settles or reads (Contract F19).

    Explicit id wins; omitted resolves the single active company, and several
    active companies is a 409 — never an unscoped settlement that can reach
    another company's bill.
    """
    try:
        return await resolve_required_entity_scope(db, entity_id)
    except (AmbiguousEntityError, NoActiveEntityError) as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc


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
async def settle_bill(
    bill_id: uuid.UUID,
    data: BillSettle,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose bill is settled. A bill belonging to another "
            "company answers 404 — no cross-book settlement."
        ),
    ),
    current_user: User = Depends(_require_bill_settler),
    db: AsyncSession = Depends(get_db),
) -> BillSettlementResponse:
    """F64-3b-2: full settlement at the cash the bank actually paid.

    The authenticated actor is passed through: the payment journal the
    settlement creates goes through the same approval gate as any other
    posting, and the bill must belong to the request's company.
    """
    scope = await _resolve_scope(db, entity_id)
    try:
        return await BillSettlementService.settle_bill(
            db,
            bill_id,
            data,
            user_id=current_user.id,
            entity_id=scope,
        )
    except BillSettlementError as exc:
        raise _bill_error(exc) from exc


@router.get(
    "/{bill_id}/settlement",
    response_model=BillSettlementResponse,
    summary="Read the stored bill settlement and realised difference",
    responses={404: {"description": "The bill has no settlement"}},
)
async def get_settlement(
    bill_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose settlement is read; another company's "
            "allocation answers 404."
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> BillSettlementResponse:
    settlement = await BillSettlementService.get_settlement(
        db, bill_id, entity_id=await _resolve_scope(db, entity_id)
    )
    if settlement is None:
        raise HTTPException(
            status_code=404, detail="This bill has no settlement."
        )
    return settlement
