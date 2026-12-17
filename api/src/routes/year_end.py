"""FastAPI routes for year-end close, accounts pack and filing periods."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.entity import Entity
from src.models.user import User
from src.models.year_end import FilingPeriod
from src.services.fiscal_year_service import FiscalYearError, FiscalYearService
from src.services.year_end_close_service import (
    ReviewResult,
    YearEndApprovalRequiredError,
    YearEndAuthorizationError,
    YearEndBlockedError,
    YearEndCloseService,
    YearEndError,
    YearEndNotFoundError,
    YearEndStateError,
    YearEndValidationError,
)
from src.services.year_end_pack_service import YearEndPackService
from src.validators.year_end import (
    FilingPeriodCreate,
    FilingPeriodResponse,
    FilingPeriodUpdate,
    PackMetadataResponse,
    ReviewCheckResponse,
    YearEndPeriodCreate,
    YearEndPeriodResponse,
    YearEndReopenRequest,
    YearEndReviewResponse,
)

router = APIRouter(prefix="/api/v1/year-end", tags=["Year End"])
filings_router = APIRouter(prefix="/api/v1/entities", tags=["Year End"])

#: Roles allowed to read the year-end pack and filing periods.
READ_ROLES = ("owner", "admin", "accountant")
#: Roles allowed to close/reopen or edit filing periods.
WRITE_ROLES = ("owner", "admin")


def _error_response(
    exc: YearEndError | FiscalYearError,
) -> JSONResponse:
    """Map a service exception to the typed year-end API error contract."""
    if isinstance(exc, YearEndApprovalRequiredError):
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "type": "approval_required",
                    "approval_request_id": (
                        str(exc.approval_request_id)
                        if exc.approval_request_id is not None
                        else None
                    ),
                    "message": exc.message,
                }
            },
        )
    if isinstance(exc, YearEndBlockedError):
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "type": "close_blocked",
                    "message": exc.message,
                    "blockers": list(exc.blockers),
                }
            },
        )
    if isinstance(exc, YearEndAuthorizationError):
        return JSONResponse(
            status_code=403,
            content={
                "detail": {
                    "type": exc.error_type,
                    "message": exc.message,
                }
            },
        )
    if isinstance(exc, YearEndNotFoundError):
        return JSONResponse(
            status_code=404,
            content={
                "detail": {
                    "type": exc.error_type,
                    "message": exc.message,
                }
            },
        )
    if isinstance(exc, YearEndStateError):
        return JSONResponse(
            status_code=409,
            content={
                "detail": {
                    "type": exc.error_type,
                    "message": exc.message,
                }
            },
        )
    if isinstance(exc, YearEndValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "type": exc.error_type,
                    "message": exc.message,
                }
            },
        )
    if isinstance(exc, YearEndError):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": {
                    "type": exc.error_type,
                    "message": exc.message,
                }
            },
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": {
                "type": exc.error_type,
                "message": exc.message,
            }
        },
    )


def _review_response(result: ReviewResult) -> YearEndReviewResponse:
    """Convert a service review result into the API response model."""
    return YearEndReviewResponse(
        close_id=result.close_id,
        ok=result.ok,
        checks=[
            ReviewCheckResponse(
                key=check.key,
                severity=check.severity,
                ok=check.ok,
                message=check.message,
            )
            for check in result.checks
        ],
    )


def _entity_not_found(entity_id: uuid.UUID) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={
            "detail": {
                "type": "entity_not_found",
                "message": f"entity {entity_id} not found",
            }
        },
    )


def _pack_not_built(close_id: uuid.UUID) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={
            "detail": {
                "type": "pack_not_built",
                "message": (
                    f"no accounts pack has been built for close {close_id}"
                ),
            }
        },
    )


def _pack_file_not_found(filename: str) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={
            "detail": {
                "type": "pack_file_not_found",
                "message": f"pack file {filename!r} has no stored content",
            }
        },
    )


# ---------------------------------------------------------------------------
# Year-end periods / close lifecycle
# ---------------------------------------------------------------------------


@router.post(
    "/periods",
    response_model=YearEndPeriodResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Open (or return) a fiscal-year close period",
)
async def create_year_end_period(
    data: YearEndPeriodCreate,
    current_user: User = Depends(require_role(*WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> YearEndPeriodResponse | JSONResponse:
    try:
        close = await YearEndCloseService.open_period(
            db, data.entity_id, data.year_ending
        )
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    return close


@router.get(
    "/periods",
    response_model=list[YearEndPeriodResponse],
    summary="List an entity's fiscal-year close periods",
)
async def list_year_end_periods(
    entity_id: uuid.UUID = Query(...),
    current_user: User = Depends(require_role(*READ_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> list[YearEndPeriodResponse] | JSONResponse:
    try:
        closes = await YearEndCloseService.list_periods(db, entity_id)
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    return closes


@router.post(
    "/periods/{close_id}/review",
    response_model=YearEndReviewResponse,
    summary="Run the pre-close review checks",
)
async def review_year_end_period(
    close_id: uuid.UUID,
    current_user: User = Depends(require_role(*WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> YearEndReviewResponse | JSONResponse:
    try:
        result = await YearEndCloseService.review_period(db, close_id)
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    return _review_response(result)


@router.post(
    "/periods/{close_id}/close",
    response_model=YearEndPeriodResponse,
    summary="Close a fiscal year",
)
async def close_year_end_period(
    close_id: uuid.UUID,
    current_user: User = Depends(require_role(*WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> YearEndPeriodResponse | JSONResponse:
    try:
        close = await YearEndCloseService.close_period(
            db, close_id, current_user
        )
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    return close


@router.post(
    "/periods/{close_id}/reopen",
    response_model=YearEndPeriodResponse,
    summary="Reopen a closed fiscal year",
)
async def reopen_year_end_period(
    close_id: uuid.UUID,
    data: YearEndReopenRequest,
    current_user: User = Depends(require_role(*WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> YearEndPeriodResponse | JSONResponse:
    try:
        close = await YearEndCloseService.reopen_period(
            db, close_id, current_user, data.reason
        )
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    return close


@router.get(
    "/periods/{close_id}/pack",
    response_model=PackMetadataResponse,
    summary="Get accounts-pack metadata for a close",
)
async def get_year_end_pack_metadata(
    close_id: uuid.UUID,
    current_user: User = Depends(require_role(*READ_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> PackMetadataResponse | JSONResponse:
    try:
        metadata = await YearEndPackService.get_pack_metadata(db, close_id)
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    if metadata.get("manifest") is None:
        return _pack_not_built(close_id)
    return PackMetadataResponse(**metadata)


@router.get(
    "/periods/{close_id}/pack/{filename}",
    response_model=None,
    summary="Download a file from a generated accounts pack",
)
async def download_year_end_pack_file(
    close_id: uuid.UUID,
    filename: str,
    current_user: User = Depends(require_role(*READ_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> Response:
    try:
        pack_file = await YearEndPackService.get_pack_file(
            db, close_id, filename
        )
    except (YearEndError, FiscalYearError) as exc:
        return _error_response(exc)
    if pack_file.content is None:
        return _pack_file_not_found(filename)
    return Response(
        content=pack_file.content,
        media_type=pack_file.content_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"'
        },
    )


# ---------------------------------------------------------------------------
# Filing-period CRUD
# ---------------------------------------------------------------------------


@filings_router.get(
    "/{entity_id}/filing-periods",
    response_model=list[FilingPeriodResponse],
    summary="List an entity's statutory filing periods",
)
async def list_filing_periods(
    entity_id: uuid.UUID,
    current_user: User = Depends(require_role(*READ_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> list[FilingPeriodResponse] | JSONResponse:
    entity = await db.get(Entity, entity_id)
    if entity is None:
        return _entity_not_found(entity_id)
    stmt = (
        select(FilingPeriod)
        .where(FilingPeriod.entity_id == entity_id)
        .order_by(
            FilingPeriod.start_date.desc(),
            FilingPeriod.end_date.desc(),
        )
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return rows


@filings_router.post(
    "/{entity_id}/filing-periods",
    response_model=FilingPeriodResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a statutory filing period",
)
async def create_filing_period(
    entity_id: uuid.UUID,
    data: FilingPeriodCreate,
    current_user: User = Depends(require_role(*WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> FilingPeriodResponse | JSONResponse:
    entity = await db.get(Entity, entity_id)
    if entity is None:
        return _entity_not_found(entity_id)
    try:
        FiscalYearService.validate_filing_period(
            data.regime, data.start_date, data.end_date
        )
    except FiscalYearError as exc:
        return _error_response(exc)
    row = FilingPeriod(
        entity_id=entity_id,
        regime=data.regime,
        start_date=data.start_date,
        end_date=data.end_date,
        label=data.label,
        statutory_reference=data.statutory_reference,
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@filings_router.patch(
    "/{entity_id}/filing-periods/{filing_period_id}",
    response_model=FilingPeriodResponse,
    summary="Update a statutory filing period",
)
async def update_filing_period(
    entity_id: uuid.UUID,
    filing_period_id: uuid.UUID,
    data: FilingPeriodUpdate,
    current_user: User = Depends(require_role(*WRITE_ROLES)),
    db: AsyncSession = Depends(get_db),
) -> FilingPeriodResponse | JSONResponse:
    row = await db.get(FilingPeriod, filing_period_id)
    if row is None or row.entity_id != entity_id:
        return JSONResponse(
            status_code=404,
            content={
                "detail": {
                    "type": "filing_period_not_found",
                    "message": (
                        f"filing period {filing_period_id} not found for "
                        f"entity {entity_id}"
                    ),
                }
            },
        )
    updates = data.model_dump(exclude_unset=True)
    new_regime = updates.get("regime", row.regime)
    new_start = updates.get("start_date", row.start_date)
    new_end = updates.get("end_date", row.end_date)
    try:
        FiscalYearService.validate_filing_period(
            new_regime, new_start, new_end
        )
    except FiscalYearError as exc:
        return _error_response(exc)
    for field_name, value in updates.items():
        setattr(row, field_name, value)
    await db.commit()
    await db.refresh(row)
    return row
