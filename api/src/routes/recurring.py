"""FastAPI router for Recurring Transactions & Invoices — Module 7."""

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
from src.routes._entity_scope import entity_scope
from src.services.recurring_service import (
    RecurringService,
    RecurringServiceError,
    TemplateNotFoundError,
    TemplateNotActiveError,
)
from src.validators.recurring import (
    RecurringProcessResponse,
    RecurringTemplateCreate,
    RecurringTemplateListResponse,
    RecurringTemplateResponse,
)

router = APIRouter(prefix="/api/v1/recurring", tags=["Recurring"])

logger = logging.getLogger(__name__)


def _resolved_scope(scope: object) -> Optional[uuid.UUID]:
    """The company FastAPI resolved for ``entity_scope``.

    A direct unit-test call can hold the ``Depends`` marker instead of the
    resolved company; that is not a template's owner and must not be
    compared with one.
    """
    return scope if isinstance(scope, uuid.UUID) else None


async def _resolve_process_scope(db: AsyncSession) -> Optional[uuid.UUID]:
    """The company a non-admin processing pass may act for (Kolega REC-1).

    Omitted scope resolves the single active company (409 when several are
    active — the caller must say which book to process). Companies that exist
    but are all inactive is a 409: an unattributed pass would advance (and
    draft entries into) a book no active company owns. A store that cannot
    answer is a 503, never a global pass. Only a deployment with no company
    rows at all (the legacy single ledger) resolves to ``None``.
    """
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from src.services.entity_service import (
        AmbiguousEntityError,
        get_active_entity,
    )

    try:
        entity = await get_active_entity(db)
    except AmbiguousEntityError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except (ProgrammingError, OperationalError):
        # A pre-F11 schema has no entities table: the legacy single ledger.
        logger.warning(
            "Recurring process: no entities table; keeping legacy scope",
            exc_info=True,
        )
        return None
    except Exception as exc:  # noqa: BLE001 — fail closed
        logger.exception("Recurring process entity scope failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "Entity scope could not be resolved; refusing an unscoped "
                "recurring pass"
            ),
        ) from exc

    if entity is not None:
        return entity.id

    try:
        rows = (await db.execute(select(Entity.id).limit(1))).scalars().all()
    except (ProgrammingError, OperationalError):
        return None
    except Exception as exc:  # noqa: BLE001 — fail closed
        logger.exception("Recurring process entity probe failed")
        raise HTTPException(
            status_code=503,
            detail=(
                "Entity scope could not be resolved; refusing an unscoped "
                "recurring pass"
            ),
        ) from exc
    if rows:
        raise HTTPException(
            status_code=409,
            detail=(
                "No active entity — every company is inactive; an explicit "
                "active entity is required before processing recurring "
                "templates"
            ),
        )
    return None


# ---------------------------------------------------------------------------
# POST /templates — Create template
# ---------------------------------------------------------------------------


@router.post(
    "/templates",
    response_model=RecurringTemplateResponse,
    summary="Create a recurring template",
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Account or contact not found"},
        422: {"description": "Validation error"},
    },
)
async def create_template(
    data: RecurringTemplateCreate,
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateResponse:
    """Create a new recurring template for transactions or invoices.

    Requires transaction_detail for transaction type, invoice_detail for invoice type.
    """
    try:
        return await RecurringService.create_template(db, data)
    except RecurringServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /templates — List templates
# ---------------------------------------------------------------------------


@router.get(
    "/templates",
    response_model=RecurringTemplateListResponse,
    summary="List recurring templates",
    status_code=status.HTTP_200_OK,
)
async def list_templates(
    template_type: Optional[str] = Query(
        None,
        description="Filter by template type: transaction or invoice",
        pattern=r"^(transaction|invoice)$",
    ),
    is_active: Optional[bool] = Query(
        None,
        description="Filter by active status",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateListResponse:
    """List recurring templates with optional type and active status filters."""
    items, total = await RecurringService.list_templates(
        db,
        template_type=template_type,
        is_active=is_active,
        limit=limit,
        offset=offset,
        entity_id=entity_id,
    )
    return RecurringTemplateListResponse(templates=items, total=total)


# ---------------------------------------------------------------------------
# GET /templates/{id} — Get template
# ---------------------------------------------------------------------------


@router.get(
    "/templates/{template_id}",
    response_model=RecurringTemplateResponse,
    summary="Get template details",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Template not found"}},
)
async def get_template(
    template_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateResponse:
    """Get a single recurring template with its transaction or invoice detail."""
    template = await RecurringService.get_template(
        db, template_id, entity_id=entity_id
    )
    if template is None:
        raise HTTPException(
            status_code=404,
            detail=f"Recurring template '{template_id}' not found",
        )
    return template


# ---------------------------------------------------------------------------
# PATCH /templates/{id} — Update template
# ---------------------------------------------------------------------------


@router.patch(
    "/templates/{template_id}",
    response_model=RecurringTemplateResponse,
    summary="Update a recurring template",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Template not found"},
        422: {"description": "Validation error"},
    },
)
async def update_template(
    template_id: uuid.UUID,
    data: RecurringTemplateCreate,
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateResponse:
    """Update a recurring template and its detail record.

    The template must belong to the request's resolved company.
    """
    try:
        return await RecurringService.update_template(
            db, template_id, data, entity_id=_resolved_scope(entity_id)
        )
    except RecurringServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# DELETE /templates/{id} — Delete template
# ---------------------------------------------------------------------------


@router.delete(
    "/templates/{template_id}",
    summary="Delete a recurring template",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={404: {"description": "Template not found"}},
)
async def delete_template(
    template_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a recurring template and its detail record."""
    try:
        await RecurringService.delete_template(
            db, template_id, entity_id=_resolved_scope(entity_id)
        )
    except TemplateNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /templates/{id}/skip — Skip next occurrence
# ---------------------------------------------------------------------------


@router.post(
    "/templates/{template_id}/skip",
    response_model=RecurringTemplateResponse,
    summary="Skip the next occurrence",
    status_code=status.HTTP_200_OK,
    responses={
        404: {"description": "Template not found"},
        422: {"description": "Template is not active"},
    },
)
async def skip_next(
    template_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateResponse:
    """Skip one occurrence: advance next_run_date without creating a record."""
    try:
        return await RecurringService.skip_next(
            db, template_id, entity_id=_resolved_scope(entity_id)
        )
    except TemplateNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except TemplateNotActiveError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /templates/{id}/pause — Pause template
# ---------------------------------------------------------------------------


@router.post(
    "/templates/{template_id}/pause",
    response_model=RecurringTemplateResponse,
    summary="Pause a recurring template",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Template not found"}},
)
async def pause_template(
    template_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateResponse:
    """Pause a template (set is_active=False)."""
    try:
        return await RecurringService.pause_template(
            db, template_id, entity_id=_resolved_scope(entity_id)
        )
    except TemplateNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /templates/{id}/resume — Resume template
# ---------------------------------------------------------------------------


@router.post(
    "/templates/{template_id}/resume",
    response_model=RecurringTemplateResponse,
    summary="Resume a paused template",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Template not found"}},
)
async def resume_template(
    template_id: uuid.UUID,
    entity_id: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> RecurringTemplateResponse:
    """Resume a paused template (set is_active=True).

    If next_run_date is in the past, it is set to today.
    """
    try:
        return await RecurringService.resume_template(
            db, template_id, entity_id=_resolved_scope(entity_id)
        )
    except TemplateNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /process — Process all due templates
# ---------------------------------------------------------------------------


@router.post(
    "/process",
    response_model=RecurringProcessResponse,
    summary="Process all due recurring templates",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Forbidden"},
        409: {"description": "The caller's company cannot be resolved"},
        503: {"description": "Entity scope could not be resolved"},
    },
)
async def process_due(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> RecurringProcessResponse:
    """Trigger processing of due recurring templates.

    Creates transactions or invoices for every active template with
    next_run_date <= today, then advances their schedule.

    Kolega REC-1: an owner/admin runs the global pass (it is the account's
    timer, exactly what the scheduler does). Everyone else is scoped to their
    company: only that company's due templates are processed, and a
    deployment whose active company cannot be resolved refuses (409/503)
    rather than processing every book.
    """
    if current_user.role in ("owner", "admin"):
        result = await RecurringService.process_due_templates(db)
    else:
        scope = await _resolve_process_scope(db)
        result = await RecurringService.process_due_templates(
            db, entity_id=scope
        )
    failed = len(result.failures)
    message = f"Processed {result.processed} due template(s)"
    if failed:
        message += f"; {failed} failed"
    return RecurringProcessResponse(
        processed=result.processed,
        failed=failed,
        failures=[
            f"{template_id}: {reason}"
            for template_id, reason in result.failures
        ],
        message=message,
    )
