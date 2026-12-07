"""FastAPI router for HMRC MTD VAT Submissions — Module 8."""

from __future__ import annotations

import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.entity import Entity
from src.models.user import User
from src.services.mtd_service import (
    MtdAuthenticationError,
    MtdRateLimitedError,
    MtdService,
    MtdServiceError,
    MtdSubmissionError,
    MtdSubmissionRateLimiter,
    MtdValidationError,
    VatReturnAlreadySubmittedError,
    VatReturnNotFoundError,
)
from src.validators.mtd import (
    ObligationResponse,
    SubmissionStatusResponse,
    SubmitResponse,
    HmrcConnectionResponse,
)

router = APIRouter(prefix="/api/v1/mtd", tags=["MTD - HMRC"])

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# MTD is a UK fact (F63-4 F) and one company's filing (Kolega MTD-1)
# ---------------------------------------------------------------------------


async def _require_gb_entity(db: AsyncSession) -> Optional[Entity]:
    """Resolve the caller's company for an MTD call and refuse a non-GB one.

    This is the implicit-scope entry point: it resolves the single active
    company (409 when several are active, 409 when every company is
    inactive, 503 when the store cannot answer) and returns ``None`` only for
    the legacy deployment with no company rows at all. The GB gate runs
    before any HMRC call or read (F63-4).

    It takes only the session because every MTD route resolves the implicit
    scope through it; :func:`_resolve_mtd_entity` is the explicit-id variant.
    """
    entity = await _resolve_mtd_entity(db, None)
    _require_gb_entity_object(entity)
    return entity


def _require_gb_entity_object(entity: Optional[Entity]) -> None:
    """Refuse a non-GB entity with 409 before any HMRC call or read.

    MTD VAT is an HMRC service: a US company's sales tax return is not a
    9-box return and does not go to HMRC. ``None`` is the legacy deployment,
    which is a UK book.
    """
    if entity is None:
        return
    if (getattr(entity, "jurisdiction", None) or "").strip().upper() != "GB":
        raise HTTPException(
            status_code=409,
            detail=(
                f"MTD is a UK service; entity {entity.name} is "
                f"{entity.jurisdiction}"
            ),
        )


async def _mtd_scope(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID],
) -> Optional[Entity]:
    """The company an MTD route acts for: explicit id, else the active one.

    The explicit path validates the id (404 unknown/inactive) and applies the
    GB gate itself; the implicit path goes through ``_require_gb_entity``.
    """
    if entity_id is None:
        return await _require_gb_entity(db)
    entity = await _resolve_mtd_entity(db, entity_id)
    _require_gb_entity_object(entity)
    return entity


async def _resolve_mtd_entity(
    db: AsyncSession,
    entity_id: Optional[uuid.UUID] = None,
) -> Optional[Entity]:
    """The company this MTD call acts for, or ``None`` for the legacy book.

    An explicit ``entity_id`` must name an ACTIVE company (404 otherwise).
    Omitted resolves the single active entity; several active entities is a
    409 (the caller must say which company is filing); companies that exist
    but are all inactive is a 409 too, because an unattributed HMRC filing
    would name a book no active company owns. A resolution failure is a 503
    — never a silent unscoped filing. Only a deployment with no company rows
    at all (the legacy single UK ledger) keeps the global scope.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.services.entity_service import (
        AmbiguousEntityError,
        EntityNotFoundError,
        get_active_entity,
        require_active_entity,
    )

    if entity_id is not None:
        try:
            return await require_active_entity(db, entity_id)
        except EntityNotFoundError as exc:
            raise HTTPException(
                status_code=exc.status_code, detail=exc.message
            ) from None
        except Exception as exc:  # noqa: BLE001 — fail closed, never unscoped
            logger.exception("MTD explicit entity lookup failed")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped MTD request"
                ),
            ) from exc

    try:
        entity = await get_active_entity(db)
    except AmbiguousEntityError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from None
    except (ProgrammingError, OperationalError) as exc:
        # Never fail open. A database error is "I could not check", not the
        # legacy single-ledger deployment; serving the unscoped book on an
        # outage would let a filing name no company. A pre-F11 schema without
        # the entities table also refuses rather than guessing.
        logger.exception("MTD entity scope resolution failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "Entity scope could not be resolved; refusing an unscoped "
                "MTD request"
            ),
        ) from exc
    except Exception as exc:  # noqa: BLE001 — fail closed, never unscoped
        logger.exception("MTD entity scope resolution failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "Entity scope could not be resolved; refusing an unscoped "
                "MTD request"
            ),
        ) from exc

    if entity is None:
        # "No active entity" and "no companies at all" are different facts.
        # Only the second is a legacy book; the first is nobody's book.
        try:
            rows = (
                await db.execute(select(Entity.id).limit(1))
            ).scalars().all()
        except (ProgrammingError, OperationalError) as exc:
            logger.exception("MTD entity probe failed")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped MTD request"
                ),
            ) from exc
        except Exception as exc:  # noqa: BLE001 — fail closed
            logger.exception("MTD entity probe failed")
            raise HTTPException(
                status_code=503,
                detail=(
                    "Entity scope could not be resolved; refusing an "
                    "unscoped MTD request"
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
    return entity


# ---------------------------------------------------------------------------
# POST /submit/{vat_return_id} — Submit VAT return to HMRC
# ---------------------------------------------------------------------------


@router.post(
    "/submit/{vat_return_id}",
    response_model=SubmitResponse,
    summary="Submit a 9-box VAT return to HMRC",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "VAT return not found"},
        409: {"description": "VAT return already submitted, or the active entity is not a UK one"},
        422: {"description": "MTD digital link validation failed"},
        502: {"description": "HMRC submission or authentication failure"},
    },
)
async def submit_vat_return(
    vat_return_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose return is being filed (Kolega MTD-1); "
            "another company's return answers 404 before any HMRC call. "
            "Omitted resolves the single active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SubmitResponse:
    """Submit a calculated 9-box UK VAT return to HMRC's MTD VAT API.

    Performs MTD digital-link validation before submission:
    - All 9 box figures must be traceable to source transactions.
    - Box 3 = Box 1 + Box 2, Box 5 = Box 3 - Box 4.

    Stores the HMRC correlation ID and submission receipt upon success.

    Requires OAuth 2.0 credentials (HMRC_CLIENT_ID, HMRC_CLIENT_SECRET).
    Includes fraud-prevention headers as required by HMRC.

    F63-4: a non-GB entity is refused with 409 before HMRC is touched.
    Kolega MTD-1: the filing is scoped to the caller's company even when a
    shared HMRC VRN is configured, a duplicate filing is a 409, and one
    operator cannot file more than one return inside the submission window
    (429 with Retry-After).
    """
    entity = await _mtd_scope(db, entity_id)
    rate_key = (
        f"user:{current_user.id}:"
        f"{entity.id if entity is not None else 'legacy'}"
    )
    try:
        slot = MtdSubmissionRateLimiter.acquire(rate_key)
    except MtdRateLimitedError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from None
    try:
        if entity is None:
            # Legacy deployment (no company rows at all): the pre-scope call
            # shape, which is also the seam the route tests replace.
            return await MtdService.submit_vat_return(db, vat_return_id)
        return await MtdService.submit_vat_return(
            db, vat_return_id, entity_id=entity.id
        )
    except VatReturnNotFoundError as exc:
        # The return is missing or another company's — the request never
        # reached HMRC, so it must not consume the filing window. The slot
        # is given back before the refusal is returned.
        MtdSubmissionRateLimiter.release(rate_key, slot)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatReturnAlreadySubmittedError as exc:
        # A duplicate filing is refused before HMRC is called; it is not a
        # submission attempt and must not throttle the next real one.
        MtdSubmissionRateLimiter.release(rate_key, slot)
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except MtdRateLimitedError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail=exc.message,
            headers={"Retry-After": str(exc.retry_after_seconds)},
        )
    except MtdValidationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except MtdAuthenticationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except MtdSubmissionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except MtdServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /obligations — Get VAT obligations from HMRC
# ---------------------------------------------------------------------------


@router.get(
    "/obligations",
    response_model=ObligationResponse,
    summary="Get VAT obligations from HMRC",
    status_code=status.HTTP_200_OK,
    responses={
        409: {"description": "The active entity is not a UK one"},
        502: {"description": "HMRC API unreachable"},
    },
)
async def get_obligations(
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company the obligations are read for (Kolega MTD-1); "
            "omitted resolves the single active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> ObligationResponse:
    """Fetch open VAT obligations (filing periods) from HMRC MTD API.

    Returns a list of open periods with their due dates.
    Uses HMRC_VRN from environment if no query parameter provided.

    F63-4: a non-GB entity is refused with 409 before HMRC is called.
    """
    entity = await _mtd_scope(db, entity_id)
    try:
        return await MtdService.get_obligations()
    except MtdServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /submissions/{submission_id} — Check submission status
# ---------------------------------------------------------------------------


@router.get(
    "/submissions/{submission_id}",
    response_model=SubmissionStatusResponse,
    summary="Check HMRC submission status",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Submission not found locally"},
        409: {"description": "The active entity is not a UK one"},
    },
)
async def get_submission_status(
    submission_id: str,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company whose receipt is read (Kolega MTD-1); another "
            "company's receipt answers 404. Omitted resolves the single "
            "active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> SubmissionStatusResponse:
    """Check the status of a previously submitted VAT return.

    Returns the current status (pending/accepted/rejected) and metadata.
    Queries the local database for stored submission receipts.

    F63-4: a non-GB entity is refused with 409 before the read.
    Kolega MTD-1: the receipt is scoped to the caller's company.
    """
    entity = await _mtd_scope(db, entity_id)
    try:
        return await MtdService.get_submission_status(
            db,
            submission_id,
            entity_id=entity.id if entity is not None else None,
        )
    except VatReturnNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except MtdServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /test-connection — Test HMRC API connectivity
# ---------------------------------------------------------------------------


@router.get(
    "/test-connection",
    response_model=HmrcConnectionResponse,
    summary="Test HMRC API connectivity",
    status_code=status.HTTP_200_OK,
    responses={
        409: {"description": "The active entity is not a UK one"},
    },
)
async def test_connection(
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description=(
            "The company the connection is tested for (Kolega MTD-1); "
            "omitted resolves the single active entity"
        ),
    ),
    db: AsyncSession = Depends(get_db),
) -> HmrcConnectionResponse:
    """Test connectivity to HMRC's MTD VAT API.

    Attempts OAuth 2.0 authentication and fetches obligations.
    Use this to verify API credentials and network connectivity.

    F63-4: a non-GB entity is refused with 409 before HMRC is called.
    """
    entity = await _mtd_scope(db, entity_id)
    return await MtdService.test_connection()
