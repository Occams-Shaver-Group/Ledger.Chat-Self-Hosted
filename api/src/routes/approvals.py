"""FastAPI router for Approval Workflows — Phase 2."""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from src.config.database import get_db
from src.middleware.auth import get_current_user, require_role
from src.models.user import User
from src.routes._entity_scope import entity_scope
from src.services.approval_service import (
    AlreadyDecidedError,
    ApprovalNotFoundError,
    ApprovalService,
    ApprovalServiceError,
    InsufficientRoleError,
    RequestNotPendingError,
    StepNotFoundError,
)
from src.validators.approval import (
    ApprovalAction,
    ApprovalCreate,
    ApprovalListResponse,
    ApprovalResponse,
    ApprovalSettingsResponse,
    ApprovalSettingsUpdate,
)

router = APIRouter(prefix="/api/v1/approvals", tags=["Approvals"])

# A separate router, not a path under /approvals: `GET /{approval_id}` is
# declared first and would take `/settings` as a (failing) UUID.
settings_router = APIRouter(
    prefix="/api/v1/approval-settings", tags=["Approvals"]
)


# ---------------------------------------------------------------------------
# POST / — Create approval request
# ---------------------------------------------------------------------------

@router.post(
    "/",
    response_model=ApprovalResponse,
    summary="Create a new approval request",
    status_code=status.HTTP_201_CREATED,
    responses={
        403: {"description": "Forbidden"},
        422: {"description": "Validation error"},
    },
)
async def create_approval(
    data: ApprovalCreate,
    current_user: User = Depends(get_current_user),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> ApprovalResponse:
    """Create an approval request.

    The amount and the tier are resolved from the referenced row (H4/H11):
    a transaction, invoice or VAT return carries its own magnitude, and a
    body that states a different one is refused. Minting also requires that
    module's write permission — a viewer may read a transaction but may not
    ask the account to release one.

    A request with no ``transaction_id``/``invoice_id``/``vat_return_id``
    has no row to read an amount from; it keeps the caller's
    ``threshold_amount`` as an explicit policy exception. Kolega APR-3: that
    exception is owner/admin only — otherwise any authenticated user could
    mint an approval for an arbitrary amount (and, at level 1, decide it).
    The internal posting gate and orchestrator call the service directly with
    no ``actor`` and are unaffected.
    """
    linked = any(
        ident is not None
        for ident in (data.transaction_id, data.invoice_id, data.vat_return_id)
    )
    if not linked and current_user.role not in ("owner", "admin"):
        raise HTTPException(
            status_code=403,
            detail=(
                "an approval request that names no transaction, invoice or "
                "VAT return may only be raised by an owner or admin"
            ),
        )
    try:
        return await ApprovalService.create_request(
            db,
            data,
            current_user.id,
            actor=current_user,
            entity_id=scope,
        )
    except ApprovalServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET /pending — My pending approvals
# ---------------------------------------------------------------------------

@router.get(
    "/pending",
    response_model=ApprovalListResponse,
    summary="Get pending approvals awaiting current user",
    status_code=status.HTTP_200_OK,
)
async def pending_approvals(
    current_user: User = Depends(get_current_user),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> ApprovalListResponse:
    """Return all pending approval requests where current user can approve.

    Round-5 finding 54544a8c: the queue is scoped to the request's resolved
    company, so a user in one company is never shown another company's
    pending payments. A request that belongs to a different book is hidden.
    """
    approvals = await ApprovalService.get_pending_approvals(
        db, current_user.id, entity_id=scope
    )
    return ApprovalListResponse(approvals=approvals, total=len(approvals))


# ---------------------------------------------------------------------------
# GET / — List all approvals (Admin/Owner)
# ---------------------------------------------------------------------------

@router.get(
    "/",
    response_model=ApprovalListResponse,
    summary="List all approval requests",
    status_code=status.HTTP_200_OK,
)
async def list_approvals(
    status_filter: Optional[str] = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: User = Depends(require_role("owner", "admin")),
    scope: Optional[uuid.UUID] = Depends(entity_scope),
    db: AsyncSession = Depends(get_db),
) -> ApprovalListResponse:
    """List the approval requests of the resolved company. Admin/Owner only.

    Round-5 finding 54544a8c: even an owner only sees the requests of the
    book the request resolved, never every company's queue.
    """
    approvals, total = await ApprovalService.list_requests(
        db,
        status_filter=status_filter,
        limit=limit,
        offset=offset,
        entity_id=scope,
    )
    return ApprovalListResponse(approvals=approvals, total=total)


# ---------------------------------------------------------------------------
# GET /{id} — Get approval detail with steps
# ---------------------------------------------------------------------------

@router.get(
    "/{approval_id}",
    response_model=ApprovalResponse,
    summary="Get approval request detail with steps",
    status_code=status.HTTP_200_OK,
    responses={404: {"description": "Approval request not found"}},
)
async def get_approval(
    approval_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ApprovalResponse:
    """Return an approval request with all its steps.

    Kolega APR-1: the detail is scoped to the requester, an approver of the
    request, a role that may decide its current level, or owner/admin; anyone
    else answers 404 (never the row's amount or comment).
    """
    result = await ApprovalService.get_request(
        db, approval_id, actor=current_user
    )
    if result is None:
        raise HTTPException(
            status_code=404,
            detail=f"Approval request '{approval_id}' not found",
        )
    return result


# ---------------------------------------------------------------------------
# POST /{id}/approve — Approve current level
# ---------------------------------------------------------------------------

@router.post(
    "/{approval_id}/approve",
    response_model=ApprovalResponse,
    summary="Approve the current level of an approval request",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Insufficient role for this level"},
        404: {"description": "Approval request not found"},
        409: {"description": "Step already decided"},
        422: {"description": "Request not pending"},
    },
)
async def approve_approval(
    approval_id: uuid.UUID,
    action: ApprovalAction = ApprovalAction(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ApprovalResponse:
    """Approve the current approval level. Advances to next level if available."""
    try:
        return await ApprovalService.approve_step(
            db,
            approval_id,
            current_user.id,
            action.comment,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except RequestNotPendingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except StepNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except AlreadyDecidedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InsufficientRoleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ApprovalServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# POST /{id}/reject — Reject + cancel
# ---------------------------------------------------------------------------

@router.post(
    "/{approval_id}/reject",
    response_model=ApprovalResponse,
    summary="Reject the current level — cancels entire request",
    status_code=status.HTTP_200_OK,
    responses={
        403: {"description": "Insufficient role for this level"},
        404: {"description": "Approval request not found"},
        409: {"description": "Step already decided"},
        422: {"description": "Request not pending"},
    },
)
async def reject_approval(
    approval_id: uuid.UUID,
    action: ApprovalAction = ApprovalAction(),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ApprovalResponse:
    """Reject the current approval level. Cancels the entire request."""
    try:
        return await ApprovalService.reject_step(
            db,
            approval_id,
            current_user.id,
            action.comment,
        )
    except ApprovalNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except RequestNotPendingError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except StepNotFoundError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except AlreadyDecidedError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except InsufficientRoleError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)
    except ApprovalServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


# ---------------------------------------------------------------------------
# GET / PUT /api/v1/approval-settings — the account's approval policy
# ---------------------------------------------------------------------------

async def _settings_response(
    db: AsyncSession,
    current_user: User,
) -> ApprovalSettingsResponse:
    """The stored policy plus what it means for *this* user's requests."""
    from src.services.approval_service import TWO_LEVEL_THRESHOLD, plan_levels

    settings = await ApprovalService.load_settings(db)
    # Everyone who could approve, and how many could approve a request that
    # this user raises (the requester never counts towards their own).
    total = await ApprovalService.count_available_approvers(db)
    independent = await ApprovalService.count_available_approvers(
        db, {current_user.id}
    )
    # Probe the top of the schedule: the first amount at which the tiering is
    # at its highest, which is above both the fixed tier line and the
    # account's own threshold.
    probe = max(TWO_LEVEL_THRESHOLD, settings.dual_approval_threshold_pence) + 1
    top = plan_levels(
        probe,
        dual_enabled=settings.dual_approval_enabled,
        threshold_pence=settings.dual_approval_threshold_pence,
        independent_approvers=independent,
    )
    return ApprovalSettingsResponse(
        dual_approval_enabled=settings.dual_approval_enabled,
        dual_approval_threshold_pence=settings.dual_approval_threshold_pence,
        updated_at=getattr(settings, "updated_at", None),
        updated_by=getattr(settings, "updated_by", None),
        available_approvers=total,
        effective_max_levels=top.levels,
    )


@settings_router.get(
    "/",
    response_model=ApprovalSettingsResponse,
    summary="Read the approval policy (owner/admin)",
)
async def read_approval_settings(
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> ApprovalSettingsResponse:
    """Return the dual-approval switch, its threshold, and what they mean here."""
    return await _settings_response(db, current_user)


@settings_router.put(
    "/",
    response_model=ApprovalSettingsResponse,
    summary="Change the approval policy (owner/admin)",
)
async def update_approval_settings(
    data: ApprovalSettingsUpdate,
    current_user: User = Depends(require_role("owner", "admin")),
    db: AsyncSession = Depends(get_db),
) -> ApprovalSettingsResponse:
    """Turn dual approval on or off, and set the amount it starts at.

    Turning it on does not by itself make the account require more than it
    can satisfy: the level count is still capped by the number of approvers,
    and the response reports the resulting ``effective_max_levels``.
    """
    await ApprovalService.save_settings(db, data, current_user.id)
    return await _settings_response(db, current_user)
