"""FastAPI router for F62 bug reports.

One POST. The interesting behaviour lives in ``bug_report_service`` and
``triage_service``; this layer only validates, authenticates and turns the
result into a receipt the user can read without learning anything about the
gate that stopped them.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.models.user import User
from src.services.bug_report_service import BugReportError, submit
from src.validators.bug_report import BugReportCreate, BugReportResponse

router = APIRouter(prefix="/api/v1/bug-reports", tags=["Bug reports"])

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
