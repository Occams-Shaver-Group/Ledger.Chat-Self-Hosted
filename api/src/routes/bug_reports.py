"""FastAPI router for F62 bug reports.

A POST and two GETs. The interesting behaviour lives in
``bug_report_service`` and ``triage_service``; this layer only validates,
authenticates and turns the result into a receipt the user can read without
learning anything about the gate that stopped them.

The GETs are the storage half of the feature. The GitHub issue carries a
redacted excerpt because the repository is public; the console, the failed
requests and the screenshot stay here and are read by the report's owner, an
admin, or the fix worker (``X-Bugfix-Worker-Token``).
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, get_current_user_or_worker
from src.models.bug_report import BugReport
from src.models.user import User
from src.services.bug_report_service import BugReportError, load_report, submit
from src.validators.bug_report import (
    BugReportCreate,
    BugReportDetail,
    BugReportResponse,
)
from src.tenancy.scope import isolated
from src.middleware.permissions import PermissionRoute

router = APIRouter(prefix="/api/v1/bug-reports", tags=["Bug reports"], route_class=PermissionRoute)

_MESSAGES = {
    "filed": "Thank you — your report was filed and is being investigated.",
    "quarantined": "Your report was held for a human to review before it goes any further.",
    "held": "Your report was saved. It is being reviewed before anything is sent.",
}


@router.post(
    "",
    response_model=BugReportResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Report a bug (screenshot, console and notes)",
    responses={
        429: {"description": "Too many reports in the last hour"},
        503: {"description": "The report could not be stored"},
    },
)
@isolated(auth="public", scope="tenant", module="bug_reports", access="write")
async def create_bug_report(
    data: BugReportCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BugReportResponse:
    """Store the report, triage it, and file it when it is safe to do so."""
    try:
        screenshot = data.decoded_screenshot()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    try:
        report = await submit(
            db,
            user=current_user,
            notes=data.notes,
            context=data.context,
            screenshot=screenshot,
            screenshot_type="image/png" if screenshot else None,
        )
    except BugReportError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)

    return BugReportResponse(
        id=report.id,
        status=report.status,
        risk_score=report.risk_score,
        triage_layer=report.triage_layer,
        issue_number=report.issue_number,
        issue_url=report.issue_url,
        message=_MESSAGES.get(report.status, "Your report was received."),
        created_at=report.created_at,
    )


async def _readable_report(
    db: AsyncSession, report_id: uuid.UUID, reader: Optional[User]
) -> BugReport:
    """The report, if this caller may see it.

    ``reader is None`` means the fix worker presented the service token. Any
    user may read their own report; owner and admin may read every report,
    because the row is the audit trail of what the app sent.
    """
    report = await load_report(db, report_id)
    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Report not found"
        )
    if (
        reader is not None
        and report.user_id != reader.id
        and reader.role not in ("owner", "admin")
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This report belongs to another user",
        )
    return report


@router.get(
    "/{report_id}",
    response_model=BugReportDetail,
    summary="Read one stored bug report (console, requests, metadata)",
    responses={
        403: {"description": "The report belongs to another user"},
        404: {"description": "No such report"},
    },
)
@isolated(auth="public", scope="tenant", module="bug_reports", access="read")
async def get_bug_report(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    reader: Optional[User] = Depends(get_current_user_or_worker),
) -> BugReportDetail:
    """The unredacted stored copy — never the public issue body."""
    report = await _readable_report(db, report_id, reader)
    return BugReportDetail(
        id=report.id,
        status=report.status,
        notes=report.notes,
        context=report.context,
        screenshot_present=report.screenshot is not None,
        screenshot_type=report.screenshot_type,
        risk_score=report.risk_score,
        triage_layer=report.triage_layer,
        triage_note=report.triage_note,
        fingerprint=report.fingerprint,
        issue_number=report.issue_number,
        issue_url=report.issue_url,
        transport_error=report.transport_error,
        created_at=report.created_at,
    )


@router.get(
    "/{report_id}/screenshot",
    summary="Download the screenshot stored with a bug report",
    responses={
        200: {"content": {"image/png": {}}},
        403: {"description": "The report belongs to another user"},
        404: {"description": "No such report, or no screenshot was captured"},
    },
)
@isolated(auth="public", scope="tenant", module="bug_reports", access="read")
async def get_bug_report_screenshot(
    report_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    reader: Optional[User] = Depends(get_current_user_or_worker),
) -> Response:
    """The image the browser captured, straight from the row."""
    report = await _readable_report(db, report_id, reader)
    if not report.screenshot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This report has no screenshot",
        )
    return Response(
        content=report.screenshot,
        media_type=report.screenshot_type or "image/png",
        headers={"Cache-Control": "private, no-store"},
    )
