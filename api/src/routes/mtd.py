"""FastAPI router for HMRC MTD VAT Submissions — Module 8."""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.services.mtd_service import (
    MtdAuthenticationError,
    MtdService,
    MtdServiceError,
    MtdSubmissionError,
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
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/mtd", tags=["MTD - HMRC"], route_class=PermissionRoute)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# MTD is a UK fact (F63-4 F)
# ---------------------------------------------------------------------------


async def _require_gb_entity(db: AsyncSession) -> None:
    """Refuse a non-GB entity with 409 before any HMRC call or read.

    MTD VAT is an HMRC service: a US company's sales tax return is not a
    9-box return and does not go to HMRC. The check is the ACTIVE entity —
    an explicit ``entity_id`` is not a parameter of this router yet — and a
    deployment with no entity keeps the legacy global behaviour, which is a
    UK book.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.services.entity_service import AmbiguousEntityError, get_active_entity

    try:
        entity = await get_active_entity(db)
    except AmbiguousEntityError as exc:
        raise HTTPException(
            status_code=exc.status_code, detail=exc.message
        ) from None
    except (ProgrammingError, OperationalError):
        # A pre-F11 schema has no entities table; that deployment is the
        # legacy single ledger (a UK book) and keeps working unchanged.
        logger.warning(
            "MTD entity scope: no entities table; keeping legacy global mode",
            exc_info=True,
        )
        return
    if entity is None:
        return
    if (entity.jurisdiction or "").strip().upper() != "GB":
        raise HTTPException(
            status_code=409,
            detail=(
                f"MTD is a UK service; entity {entity.name} is "
                f"{entity.jurisdiction}"
            ),
        )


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
@isolated(auth="authenticated", scope="entity:required", module="mtd", access="write")
async def submit_vat_return(
    vat_return_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> SubmitResponse:
    """Submit a calculated 9-box UK VAT return to HMRC's MTD VAT API.

    Performs MTD digital-link validation before submission:
    - All 9 box figures must be traceable to source transactions.
    - Box 3 = Box 1 + Box 2, Box 5 = Box 3 - Box 4.

    Stores the HMRC correlation ID and submission receipt upon success.

    Requires OAuth 2.0 credentials (HMRC_CLIENT_ID, HMRC_CLIENT_SECRET).
    Includes fraud-prevention headers as required by HMRC.

    F63-4: a non-GB entity is refused with 409 before HMRC is touched.
    """
    await _require_gb_entity(db)
    try:
        return await MtdService.submit_vat_return(db, vat_return_id)
    except VatReturnNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except VatReturnAlreadySubmittedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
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
@isolated(auth="authenticated", scope="entity:required", module="mtd", access="read")
async def get_obligations(
    db: AsyncSession = Depends(get_db),
) -> ObligationResponse:
    """Fetch open VAT obligations (filing periods) from HMRC MTD API.

    Returns a list of open periods with their due dates.
    Uses HMRC_VRN from environment if no query parameter provided.

    F63-4: a non-GB entity is refused with 409 before HMRC is called.
    """
    await _require_gb_entity(db)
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
@isolated(auth="authenticated", scope="entity:required", module="mtd", access="read")
async def get_submission_status(
    submission_id: str,
    db: AsyncSession = Depends(get_db),
) -> SubmissionStatusResponse:
    """Check the status of a previously submitted VAT return.

    Returns the current status (pending/accepted/rejected) and metadata.
    Queries the local database for stored submission receipts.

    F63-4: a non-GB entity is refused with 409 before the read.
    """
    await _require_gb_entity(db)
    try:
        return await MtdService.get_submission_status(db, submission_id)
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
@isolated(auth="authenticated", scope="entity:required", module="mtd", access="read")
async def test_connection(
    db: AsyncSession = Depends(get_db),
) -> HmrcConnectionResponse:
    """Test connectivity to HMRC's MTD VAT API.

    Attempts OAuth 2.0 authentication and fetches obligations.
    Use this to verify API credentials and network connectivity.

    F63-4: a non-GB entity is refused with 409 before HMRC is called.
    """
    await _require_gb_entity(db)
    return await MtdService.test_connection()
