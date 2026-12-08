"""FastAPI router for VAT Calculation & MTD Preview — Module 7."""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.vat_service import (
    VatFlatRateMissingError,
    VatPeriodClosedError,
    VatReturnExistsError,
    VatPeriodNotFoundError,
    VatReturnNotFoundError,
    VatService,
    VatServiceError,
)
from src.validators.vat import (
    VatAdjustmentCreate,
    VatAdjustmentResponse,
    VatAuditResponse,
    VatPeriodCreate,
    VatPeriodListResponse,
    VatPeriodResponse,
    VatReturnCalculationResponse,
    VatReturnResponse,
)

router = APIRouter(prefix="/api/v1/vat", tags=["VAT"])

logger = logging.getLogger(__name__)


async def _resolve_scope(
    db: AsyncSession, entity_id: Optional[uuid.UUID]
) -> Optional[uuid.UUID]:
    """The company a VAT request acts on (Kolega M29).

    An explicit ``entity_id`` must name an ACTIVE company: unknown or
    inactive answers 404, exactly as ``create_period`` and the vat tools
    already do — an id is never echoed back just because it was supplied.
    Omitted resolves the single active entity.  Several active entities is a
    409, and zero active entities is a 409 TOO when any company row exists:
    every company is inactive, so a ``None`` scope would list or read a book
    that no active company owns.  Only a deployment with no companies at all
    keeps the legacy NULL scope.  Delegates to the one F19/F20 resolver every
    other scoped module uses.
    """
    from sqlalchemy import select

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
            raise HTTPException(status_code=exc.status_code, detail=exc.message)
        except Exception as exc:  # noqa: BLE001 — never fail open
            logger.exception("VAT explicit entity lookup failed")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped VAT request"
                ),
            ) from exc
        return entity_id

    try:
        scope = await resolve_entity_scope(db)
    except AmbiguousEntityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    if scope is None:
        # resolve_entity_scope cannot tell "no companies at all" (the legacy
        # deployment, where NULL is the only book) from "companies exist but
        # all are inactive" (where NULL is nobody's book).  Refuse the
        # second: retrieving it unscoped is the M29 leak.
        #
        # FAIL CLOSED (Kolega VAT-2): if the probe itself cannot answer — the
        # database is down, the entities table is unreadable — the request is
        # refused with a 503. The old code treated "I could not check" as "no
        # companies exist" and served an unscoped book.
        try:
            result = await db.execute(select(Entity.id).limit(1))
            entity_rows_exist = bool(result.scalars().all())
        except Exception as exc:  # noqa: BLE001 — surface, never fail open
            logger.exception(
                "VAT entity scope probe failed; refusing unscoped request"
            )
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped VAT request"
                ),
            ) from exc
        if entity_rows_exist:
            raise HTTPException(
                status_code=409,
                detail=(
                    "No active entity — every company is inactive; an "
                    "explicit active entity_id is required"
                ),
            )
    return scope


# ---------------------------------------------------------------------------
# POST /periods — Create VAT period
# ---------------------------------------------------------------------------


@router.post(
    "/periods",
    response_model=VatPeriodResponse,
    summary="Create a new VAT period",
    status_code=status.HTTP_201_CREATED,
    responses={
        409: {
            "description": (
                "The company already has this exact period, or several "
                "active entities need an explicit entity_id"
            )
        },
        422: {"description": "Validation error or missing flat_rate_percentage"},
    },
)
async def create_period(
    data: VatPeriodCreate,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose book this period reports (Kolega M29); "
            "omitted resolves the single active entity, and several active "
            "entities is a 409"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> VatPeriodResponse:
    """Create a new VAT return period (typically quarterly).

    Supports standard, cash, and flat_rate schemes. The period belongs to
    the company that reports it; a repeat of the same company and date
    range is a 409.

    An explicit ``entity_id`` is validated by the service through
    ``resolve_vat_scope`` → ``require_active_entity``: an unknown or
    inactive company is a 404, an ambiguous deployment a 409, and a
    scope-probe failure a 503.  That is the same rule (and the same
    helper) the other VAT endpoints resolve first; re-resolving it in the
    route would repeat the lookup without adding a check.
    """
    try:
        return await VatService.create_period(db, data, entity_id=entity_id)
    except (VatFlatRateMissingError, VatServiceError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /periods — List VAT periods
# ---------------------------------------------------------------------------


@router.get(
    "/periods",
    response_model=VatPeriodListResponse,
    summary="List VAT periods",
    status_code=status.HTTP_200_OK,
    responses={
        409: {"description": "Several active entities need an explicit entity_id"}
    },
)
async def list_periods(
    status_filter: Optional[str] = Query(
        None, alias="status", description="Filter by status (open|closed)"
    ),
    scheme: Optional[str] = Query(
        None, description="Filter by scheme (standard|cash|flat_rate)"
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose periods are listed (Kolega M29); omitted "
            "resolves the single active entity, and several active entities "
            "is a 409"
        ),
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> VatPeriodListResponse:
    """List VAT periods with optional status, scheme and company filters."""
    scope = await _resolve_scope(db, entity_id)
    items, total = await VatService.list_periods(
        db,
        status=status_filter,
        scheme=scheme,
        limit=limit,
        offset=offset,
        entity_id=scope,
    )
    return VatPeriodListResponse(periods=items, total=total)


# ---------------------------------------------------------------------------
# POST /periods/{period_id}/calculate — Calculate 9-box return
# ---------------------------------------------------------------------------


@router.post(
    "/periods/{period_id}/calculate",
    response_model=VatReturnCalculationResponse,
    summary="Calculate 9-box VAT return for a period",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Period not found"},
        409: {"description": (
            "A return already exists and lost a race to amend, or several "
            "active entities need an explicit entity_id"
        )},
        422: {"description": "Period is already closed"},
    },
)
async def calculate_return(
    period_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "Caller's company scope (Kolega M29). A period that belongs to "
            "another company answers 404; omitted resolves the single active "
            "entity, and several active entities is a 409"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> VatReturnCalculationResponse:
    """Calculate a complete 9-box UK VAT return for the given period.

    Only the period's own company's posted transactions are summed; a
    period with no company (legacy) sums only legacy rows.
    Queries all posted transactions within the period and computes:
    - Box 1: VAT due on sales (output VAT)
    - Box 2: VAT due on EU acquisitions (0 for MVP)
    - Box 3: Total output VAT (Box 1 + Box 2)
    - Box 4: VAT reclaimed on purchases (input VAT)
    - Box 5: Net VAT (Box 3 - Box 4). Positive = payable, Negative = reclaimable.
    - Box 6: Total sales excluding VAT
    - Box 7: Total purchases excluding VAT
    - Box 8: EU sales (0 for MVP)
    - Box 9: EU acquisitions (0 for MVP)

    Includes full MTD digital-link audit trail.
    """
    try:
        scope = await _resolve_scope(db, entity_id)
        return await VatService.calculate_return(
            db, period_id, entity_id=scope
        )
    except VatPeriodNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatPeriodClosedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatFlatRateMissingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatReturnExistsError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatServiceError as exc:
        # A filed return refuses recalculation (409): HMRC's record must not
        # be overwritten by a local recalculation without an authorised
        # correction. The base class last maps it instead of a 500.
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /returns/{return_id} — Get VAT return
# ---------------------------------------------------------------------------


@router.get(
    "/returns/{return_id}",
    response_model=VatReturnResponse,
    summary="Get a VAT return by ID",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Return not found"},
        409: {"description": "Several active entities need an explicit entity_id"},
    },
)
async def get_return(
    return_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "Caller's company scope (Kolega M29). Another company's return "
            "answers 404; omitted resolves the single active entity, and "
            "several active entities is a 409"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> VatReturnResponse:
    """Return a single VAT return with its 9-box figures."""
    scope = await _resolve_scope(db, entity_id)
    try:
        vat_return = await VatService.get_return(
            db, return_id, entity_id=scope
        )
    except VatServiceError as exc:
        # A return detached from its period's company is refused (409),
        # never served with figures that belong to another book.
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from exc
    if vat_return is None:
        raise HTTPException(
            status_code=404,
            detail=f"VAT return '{return_id}' not found",
        )
    return vat_return


# ---------------------------------------------------------------------------
# GET /returns/{return_id}/audit — Audit trail
# ---------------------------------------------------------------------------


@router.get(
    "/returns/{return_id}/audit",
    response_model=VatAuditResponse,
    summary="Get VAT return audit trail",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Return not found"},
        409: {"description": "Several active entities need an explicit entity_id"},
    },
)
async def get_audit_trail(
    return_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "Caller's company scope (Kolega M29). Another company's return "
            "answers 404; omitted resolves the single active entity, and "
            "several active entities is a 409"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> VatAuditResponse:
    """Return the full MTD digital-link audit trail for a VAT return.

    Shows how each box figure is derived from source transactions.
    """
    try:
        scope = await _resolve_scope(db, entity_id)
        return await VatService.get_audit_trail(
            db, return_id, entity_id=scope
        )
    except VatReturnNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatPeriodNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /returns/{return_id}/adjustment — Manual adjustment
# ---------------------------------------------------------------------------


@router.post(
    "/returns/{return_id}/adjustment",
    response_model=VatAdjustmentResponse,
    summary="Add a manual adjustment to a VAT return box",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Return not found"},
        409: {"description": "Several active entities need an explicit entity_id"},
        422: {"description": "Invalid box number"},
    },
)
async def add_adjustment(
    return_id: uuid.UUID,
    data: VatAdjustmentCreate,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "Caller's company scope (Kolega M29). Another company's return "
            "answers 404; omitted resolves the single active entity, and "
            "several active entities is a 409"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> VatAdjustmentResponse:
    """Add a manual adjustment to any of the 9 boxes.

    Updates the box value and records the adjustment for MTD audit trail.
    Dependent boxes (box3 = box1 + box2, box5 = box3 - box4) are recalculated.
    """
    try:
        scope = await _resolve_scope(db, entity_id)
        return await VatService.add_adjustment(
            db, return_id, data, entity_id=scope
        )
    except VatReturnNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
