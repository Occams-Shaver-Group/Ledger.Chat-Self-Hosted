"""FastAPI router for Core Financial Reports — Module 8."""

from __future__ import annotations

import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import require_role
from src.models.entity import Entity
from src.models.report import ScheduledReport
from src.models.user import User
from src.services.report_render import (
    render_report_csv,
    render_report_html,
    render_report_pdf,
    report_filename,
)
from src.services.report_service import (
    InvalidReportParameterError,
    ReportService,
    ReportServiceError,
    ReportTemplateNotFoundError,
    ScheduledReportNotFoundError,
    validate_report_recipient,
)
from src.validators.report import (
    ReportRunRequest,
    ReportRunResponse,
    ReportTemplateListResponse,
    ReportTemplateResponse,
    ScheduleReportCreate,
    ScheduledReportListResponse,
    ScheduledReportResponse,
)

router = APIRouter(prefix="/api/v1/reports", tags=["Reports"])


async def _schedule_scope(
    db: AsyncSession, entity_id: Optional[uuid.UUID]
) -> Optional[uuid.UUID]:
    """Resolve the company a schedule request may touch (Kolega SEC-R4)."""
    try:
        return await ReportService.resolve_scope(db, entity_id)
    except ReportServiceError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": getattr(exc, "code", None) or "report_scope_error",
                "message": exc.message,
            },
        )


# ---------------------------------------------------------------------------
# GET /templates — List report templates
# ---------------------------------------------------------------------------


@router.get(
    "/templates",
    response_model=ReportTemplateListResponse,
    summary="List available report templates",
    status_code=status.HTTP_200_OK,
)
async def list_templates(
    category: Optional[str] = Query(
        None,
        description="Filter by category (financial|tax|management|other)",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
) -> ReportTemplateListResponse:
    """Return all available report templates with optional category filter."""
    items, total = await ReportService.list_templates(
        db,
        category=category,
        limit=limit,
        offset=offset,
    )
    return ReportTemplateListResponse(templates=items, total=total)


# ---------------------------------------------------------------------------
# GET /templates/{template_id} — Get report template
# ---------------------------------------------------------------------------


@router.get(
    "/templates/{template_id}",
    response_model=ReportTemplateResponse,
    summary="Get a report template by ID",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Template not found"}},
)
async def get_template(
    template_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> ReportTemplateResponse:
    """Return a single report template by ID."""
    tmpl = await ReportService.get_template(db, template_id)
    if tmpl is None:
        raise HTTPException(
            status_code=404,
            detail=f"Report template '{template_id}' not found",
        )
    return tmpl


async def _rendered_report_entity(
    db: AsyncSession, entity_id: Optional[uuid.UUID]
):
    """Best-effort company header for a rendered document.

    The figures have already been scoped by ``ReportService.run``. This only
    supplies the name and currency the printable header shows; a lookup
    failure or a legacy no-entity book must not turn a valid report into an
    error, so the caller falls back to the renderer's neutral header.
    """
    try:
        if entity_id is not None:
            return await db.get(Entity, entity_id)
        from src.services.entity_service import get_active_entity

        return await get_active_entity(db)
    except Exception:  # noqa: BLE001 — a header name is best-effort
        return None


# ---------------------------------------------------------------------------
# POST /run — Run a report
# ---------------------------------------------------------------------------


@router.post(
    "/run",
    response_model=ReportRunResponse,
    summary="Run a financial report",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Report template or entity not found"},
        409: {"description": "Several active entities need an explicit entity_id"},
        422: {"description": "Invalid parameters"},
        503: {"description": "Entity scope could not be resolved"},
    },
)
async def run_report(
    data: ReportRunRequest,
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Run any supported financial report by template_name.

    Supported templates:
    - profit_and_loss: Revenue - Direct Costs = Gross Profit - Expenses = Net Profit
    - balance_sheet: Assets = Liabilities + Equity
    - trial_balance: All accounts with debit/credit totals, verified zero difference
    - aged_ar: Aged Accounts Receivable (0-30, 31-60, 61-90, 90+ days)
    - aged_ap: Aged Accounts Payable (0-30, 31-60, 61-90, 90+ days)

    Parameters:
    - start_date / end_date: reporting period
    - format: json (default), csv, html, pdf
    - comparison: include prior period comparison (P&L only)
    - parameters: additional report-specific parameters

    ``json`` returns the existing ``ReportRunResponse`` untouched. ``csv``,
    ``html`` and ``pdf`` render that same payload — the figures are never
    re-derived here; the PDF goes through the invoice renderer's SEC-F4 seam.

    Kolega RPT-1: ``entity_id`` is validated and resolved by the service
    before any query runs — an explicit id must name an active company, and
    an omitted id resolves the single active entity instead of pooling every
    company's transactions into one report.
    """
    try:
        result = await ReportService.run(
            db, data, require_entity_scope=True
        )
    except ReportTemplateNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InvalidReportParameterError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ReportServiceError as exc:
        # F63-6 H4: a refusal carries its machine-readable code, the way the
        # Formance route already answers an ambiguous/refused request —
        # {"type": <code>, "message": ...} — so a caller can branch on
        # cash_basis_reports_unavailable without reading prose.
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "type": getattr(exc, "code", None) or "report_service_error",
                "message": exc.message,
            },
        )

    output_format = str(data.format or "json").strip().lower()
    if output_format not in {"csv", "html", "pdf"}:
        # The JSON path is byte-for-byte what it always was.
        return result

    entity = await _rendered_report_entity(db, data.entity_id)
    payload = result.model_dump()
    report = payload.get("report")
    if not isinstance(report, dict):
        report = {}
    if not payload.get("entity_name") and not report.get("entity_name"):
        name = getattr(entity, "name", None)
        if isinstance(name, str) and name.strip():
            payload["entity_name"] = name.strip()
    if not payload.get("currency"):
        currency = getattr(entity, "currency", None)
        if isinstance(currency, str) and currency.strip():
            payload["currency"] = currency.strip().upper()

    if output_format == "csv":
        filename = report_filename(payload, "csv")
        return Response(
            content=render_report_csv(payload),
            media_type="text/csv",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"'
            },
        )
    if output_format == "html":
        filename = report_filename(payload, "html")
        return Response(
            content=render_report_html(payload),
            media_type="text/html",
            headers={
                "Content-Disposition": f'inline; filename="{filename}"'
            },
        )

    filename = report_filename(payload, "pdf")
    return Response(
        content=render_report_pdf(payload),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"'
        },
    )


# ---------------------------------------------------------------------------
# GET /schedules — List scheduled reports
# ---------------------------------------------------------------------------


@router.get(
    "/schedules",
    response_model=ScheduledReportListResponse,
    summary="List scheduled reports",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Schedule delivery is owner/admin only"},
    },
)
async def list_schedules(
    is_active: Optional[bool] = Query(
        None,
        description="Filter by active status",
    ),
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description="Company whose schedules to list; omitted resolves the "
        "single active entity",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> ScheduledReportListResponse:
    """Return all scheduled reports with optional active filter.

    M23 — every row carries ``recipient_email``: the address the books are
    mailed to. A viewer has no business reading (or collecting) those
    addresses, and the row is only useful to the owner/admin who manages
    delivery, so the read carries the same gate as create/run/delete.
    """
    scope = await _schedule_scope(db, entity_id)
    items, total = await ReportService.list_schedules(
        db,
        entity_id=scope,
        is_active=is_active,
        limit=limit,
        offset=offset,
    )
    return ScheduledReportListResponse(schedules=items, total=total)


# ---------------------------------------------------------------------------
# POST /schedules — Create scheduled report
# ---------------------------------------------------------------------------


@router.post(
    "/schedules",
    response_model=ScheduledReportResponse,
    summary="Create a scheduled report",
    status_code=status.HTTP_201_CREATED,
    responses={422: {"description": "Invalid parameters or template not found"}},
)
async def create_schedule(
    data: ScheduleReportCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> ScheduledReportResponse:
    """Schedule a report for recurring generation.

    Supported schedules: daily, weekly, monthly, quarterly.
    The report will be generated and sent to recipient_email at each scheduled run.

    M23 — a schedule is a standing order to mail P&L or balance-sheet data to
    an address of the caller's choosing. ``reports`` write access is open to
    every role (including ``viewer``), so the module matrix cannot be the
    gate; the same owner/admin pair the deployment's admin routes use is.
    """
    scope = await _schedule_scope(db, data.entity_id)
    try:
        return await ReportService.create_schedule(
            db, data, entity_id=scope
        )
    except InvalidReportParameterError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ReportServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /schedules/{schedule_id} — Get scheduled report
# ---------------------------------------------------------------------------


@router.get(
    "/schedules/{schedule_id}",
    response_model=ScheduledReportResponse,
    summary="Get a scheduled report by ID",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Schedule delivery is owner/admin only"},
        404: {"description": "Schedule not found"},
    },
)
async def get_schedule(
    schedule_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description="Company whose schedule to read; omitted resolves the "
        "single active entity",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> ScheduledReportResponse:
    """Return a single scheduled report by ID.

    M23 — the response includes the delivery address, so the read is gated
    like the list and the write endpoints.
    """
    scope = await _schedule_scope(db, entity_id)
    sched = await ReportService.get_schedule(db, schedule_id, entity_id=scope)
    if sched is None:
        raise HTTPException(
            status_code=404,
            detail=f"Scheduled report '{schedule_id}' not found",
        )
    return sched


# ---------------------------------------------------------------------------
# POST /schedules/{schedule_id}/run — Run a schedule now
# ---------------------------------------------------------------------------


@router.post(
    "/schedules/{schedule_id}/run",
    summary="Run a scheduled report now",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Schedule not found"},
        422: {"description": "Schedule is inactive"},
    },
)
async def run_schedule(
    schedule_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description="Company whose schedule to run; omitted resolves the "
        "single active entity",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> dict[str, Any]:
    """Generate and (when SMTP is configured) mail one schedule immediately.

    The outcome is honest: ``sent`` only when the mailer accepted the
    message, ``no_mailer`` when a recipient exists but SMTP is not set,
    ``generated`` when there is no recipient, ``failed`` when something
    raised (``error`` says what).

    M23 — running a schedule mails the report now, so it carries the same
    owner/admin gate as creating one. The recipient is re-validated here as
    well: a row created before the gate existed must not become a way to
    mail an outside address.
    """
    from src.scheduler.service import SchedulerService

    scope = await _schedule_scope(db, entity_id)
    schedule = await db.get(ScheduledReport, schedule_id)
    if schedule is None or getattr(schedule, "entity_id", None) != scope:
        raise HTTPException(
            status_code=404,
            detail=f"Scheduled report '{schedule_id}' not found",
        )
    if not schedule.is_active:
        raise HTTPException(status_code=422, detail="Schedule is not active")
    try:
        validate_report_recipient(schedule.recipient_email)
    except InvalidReportParameterError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    return await SchedulerService.run_schedule(db, schedule)


# ---------------------------------------------------------------------------
# DELETE /schedules/{schedule_id} — Delete scheduled report
# ---------------------------------------------------------------------------


@router.delete(
    "/schedules/{schedule_id}",
    summary="Delete a scheduled report",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Schedule not found"}},
)
async def delete_schedule(
    schedule_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Query(
        None,
        description="Company whose schedule to delete; omitted resolves the "
        "single active entity",
    ),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_role("owner", "admin")),
) -> None:
    """Delete a scheduled report configuration.

    M23 — a viewer must not be able to remove (or, before the gate, create
    and run) a standing delivery of financial statements.
    """
    scope = await _schedule_scope(db, entity_id)
    deleted = await ReportService.delete_schedule(
        db, schedule_id, entity_id=scope
    )
    if not deleted:
        raise HTTPException(
            status_code=404,
            detail=f"Scheduled report '{schedule_id}' not found",
        )
