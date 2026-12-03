"""Business logic for Approval Workflows — ApprovalService.

Handles multi-level approval for transactions, invoices, and VAT returns.

The requirement is a **policy**, not a constant. Three things decide it, in
this order:

1. the account's settings — dual approval off means one decision, on means
   the tiered schedule applies from its threshold upwards;
2. the amount — the tier schedule below;
3. the number of *independent* approvers that exist — the requester cannot
   approve their own request, so L levels need L users besides the requester.
   A requirement above that count is not a control, it is a dead end, and the
   level count is capped at what the account can actually satisfy.

Tier schedule (used once dual approval is on and the amount is at or above
the threshold):
  0-£500      = 1 level  (auto-approve)
  £500-£2,000 = 2 levels
  >£2,000     = 3 levels

Required approvers per tier:
  Level 1 = bookkeeper, accountant
  Level 2 = accountant, admin
  Level 3 = admin, owner
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.models.approval import (
    SETTINGS_ID,
    ApprovalRequest,
    ApprovalSettings,
    ApprovalStep,
)
from src.models.invoice import Invoice
from src.models.transaction import Transaction
from src.models.user import User
from src.models.vat import VatReturn
from src.tenancy.scope_enforcement import current_entity_scope
from src.validators.approval import (
    ApprovalCreate,
    ApprovalResponse,
    ApprovalSettingsUpdate,
    ApprovalStepResponse,
    ApprovalListResponse,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Custom exceptions
# ---------------------------------------------------------------------------

class ApprovalServiceError(Exception):
    """Base exception for approval service errors."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class ApprovalNotFoundError(ApprovalServiceError):
    """Approval request not found."""

    def __init__(self, approval_id: uuid.UUID) -> None:
        super().__init__(
            f"Approval request '{approval_id}' not found",
            status_code=404,
        )


class StepNotFoundError(ApprovalServiceError):
    """Approval step not found."""

    def __init__(self, approval_id: uuid.UUID, level: int) -> None:
        super().__init__(
            f"Approval step for request '{approval_id}' level {level} not found",
            status_code=404,
        )


class AlreadyDecidedError(ApprovalServiceError):
    """Step has already been approved or rejected."""

    def __init__(self, approval_id: uuid.UUID, level: int, current_status: str) -> None:
        super().__init__(
            f"Approval step level {level} for request '{approval_id}' "
            f"is already '{current_status}'",
            status_code=409,
        )


class InsufficientRoleError(ApprovalServiceError):
    """User role is not sufficient for this approval level."""

    def __init__(self, level: int, user_role: str, allowed_roles: tuple[str, ...]) -> None:
        super().__init__(
            f"User role '{user_role}' is not sufficient for level {level}. "
            f"Required: one of {allowed_roles}",
            status_code=403,
        )


class RequestNotPendingError(ApprovalServiceError):
    """Approval request is not in pending status."""

    def __init__(self, approval_id: uuid.UUID, current_status: str) -> None:
        super().__init__(
            f"Approval request '{approval_id}' has status '{current_status}', "
            f"expected 'pending'",
            status_code=422,
        )


# ---------------------------------------------------------------------------
# Threshold tier helpers
# ---------------------------------------------------------------------------

# Amount boundaries in pence
AUTO_APPROVE_THRESHOLD = 50000   # £500.00
TWO_LEVEL_THRESHOLD = 200000    # £2,000.00

# Allowed roles per level
LEVEL_ROLES: dict[int, tuple[str, ...]] = {
    1: ("bookkeeper", "accountant"),
    2: ("accountant", "admin"),
    3: ("admin", "owner"),
}

#: Roles that can decide at least the lowest level — what "an approver" means
#: when counting how many independent decisions an account can actually make.
APPROVER_ROLES: tuple[str, ...] = ("owner", "admin", "accountant", "bookkeeper")


def calculate_levels(amount_pence: int) -> int:
    """Return the number of approval levels required for a given amount.

    Tier 1 (0-£500):     1 level — auto-approve
    Tier 2 (£500-£2,000): 2 levels
    Tier 3 (>£2,000):     3 levels
    """
    if amount_pence < AUTO_APPROVE_THRESHOLD:
        return 1
    elif amount_pence <= TWO_LEVEL_THRESHOLD:
        return 2
    else:
        return 3


def _mode_for_levels(levels: int) -> str:
    if levels <= 1:
        return "single"
    if levels == 2:
        return "dual"
    return "triple"


@dataclass(frozen=True)
class ApprovalPlan:
    """What a request requires, and why.

    ``levels`` is the number of distinct approving users needed.
    ``auto_approve`` means no human decision is required at all.
    ``solo_approver`` means the only possible decision is the requester's own,
    because no other active user exists — recorded on the request so the
    audit trail shows a self-authorised payment rather than implying a second
    signature that never existed.
    """

    levels: int
    auto_approve: bool
    solo_approver: bool
    mode: str


def single_signer_book() -> bool:
    """True when the deployment is a trial book with exactly one human signer.

    The sandbox is a shared demo: every visitor gets an ephemeral user row, so
    counting rows in ``users`` makes a one-person trial look like a committee
    and re-introduces a second signature that no one can ever give. The
    environment says what the book is; the policy must not infer it from the
    number of generated demo accounts.
    """
    return os.getenv("SANDBOX_MODE", "").strip().lower() in ("1", "true", "yes")


def plan_levels(
    amount_pence: int,
    *,
    dual_enabled: bool = False,
    threshold_pence: int = AUTO_APPROVE_THRESHOLD,
    independent_approvers: int = 0,
    single_signer: bool = False,
) -> ApprovalPlan:
    """Decide what the account can and should require for this amount.

    Pure: no database, no session. The caller supplies the policy and the
    number of independent approvers, which is what makes the rule testable
    without inventing users. ``single_signer`` states that the book has one
    human decision-maker by design (a trial), so no other approver exists
    regardless of how many account rows the deployment created.
    """
    amount = max(0, int(amount_pence))
    others = 0 if single_signer else max(0, int(independent_approvers))
    threshold = max(1, int(threshold_pence))

    if not dual_enabled:
        tier = 1
        auto_line = AUTO_APPROVE_THRESHOLD
    elif amount < threshold:
        tier = 1
        auto_line = min(AUTO_APPROVE_THRESHOLD, threshold)
    else:
        # The admin's threshold decides where dual control *starts*; the
        # fixed schedule decides how many levels once it has started.
        tier = max(2, calculate_levels(amount))
        auto_line = min(AUTO_APPROVE_THRESHOLD, threshold)

    levels = min(tier, max(others, 1))
    auto_approve = amount < auto_line and levels == 1
    solo_approver = (not auto_approve) and levels == 1 and others == 0

    if auto_approve:
        mode = "not_required"
    elif solo_approver:
        mode = "self_authorised"
    else:
        mode = _mode_for_levels(levels)

    return ApprovalPlan(
        levels=levels,
        auto_approve=auto_approve,
        solo_approver=solo_approver,
        mode=mode,
    )


# ---------------------------------------------------------------------------
# ApprovalService
# ---------------------------------------------------------------------------

class ApprovalService:
    """Stateless service for approval request CRUD and lifecycle."""

    # ------------------------------------------------------------------
    # Policy — settings, available approvers, the resolved plan
    # ------------------------------------------------------------------

    @staticmethod
    async def load_settings(db: AsyncSession) -> ApprovalSettings:
        """The account's policy, or the defaults if the row is missing.

        The defaults are the safe direction: single-user auth (dual approval
        off). A missing row must not silently *raise* what the account
        requires, because that is how a request becomes undecidable.
        """
        settings = await db.get(ApprovalSettings, SETTINGS_ID)
        if settings is None:
            return ApprovalSettings(
                id=SETTINGS_ID,
                dual_approval_enabled=False,
                dual_approval_threshold_pence=AUTO_APPROVE_THRESHOLD,
            )
        return settings

    @staticmethod
    async def save_settings(
        db: AsyncSession,
        data: ApprovalSettingsUpdate,
        user_id: Optional[uuid.UUID] = None,
    ) -> ApprovalSettings:
        """Create or update the singleton policy row."""
        settings = await db.get(ApprovalSettings, SETTINGS_ID)
        if settings is None:
            settings = ApprovalSettings(
                id=SETTINGS_ID,
                dual_approval_enabled=False,
                dual_approval_threshold_pence=AUTO_APPROVE_THRESHOLD,
            )
            db.add(settings)

        if data.dual_approval_enabled is not None:
            settings.dual_approval_enabled = data.dual_approval_enabled
        if data.dual_approval_threshold_pence is not None:
            settings.dual_approval_threshold_pence = data.dual_approval_threshold_pence
        settings.updated_by = user_id
        settings.updated_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(settings)
        return settings

    @staticmethod
    async def count_available_approvers(
        db: AsyncSession,
        excluded: Optional[set[uuid.UUID]] = None,
    ) -> int:
        """How many distinct users could decide an open level.

        Excludes the requester (they cannot approve their own request) and
        anyone who has already approved a level of the request — one user
        cannot satisfy two levels (review finding 19).
        """
        stmt = (
            select(func.count())
            .select_from(User)
            .where(User.is_active.is_(True), User.role.in_(APPROVER_ROLES))
        )
        if excluded:
            stmt = stmt.where(User.id.notin_(list(excluded)))
        value = await db.scalar(stmt)
        return int(value or 0)

    @staticmethod
    async def resolve_plan(
        db: AsyncSession,
        amount_pence: int,
        requested_by: Optional[uuid.UUID] = None,
    ) -> ApprovalPlan:
        """Read the policy, count the approvers, return the plan."""
        settings = await ApprovalService.load_settings(db)
        excluded = {requested_by} if requested_by else set()
        others = await ApprovalService.count_available_approvers(db, excluded)
        return plan_levels(
            amount_pence,
            dual_enabled=settings.dual_approval_enabled,
            threshold_pence=settings.dual_approval_threshold_pence,
            independent_approvers=others,
            single_signer=single_signer_book(),
        )

    # ------------------------------------------------------------------
    # Response mapping helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _step_to_response(step: ApprovalStep) -> ApprovalStepResponse:
        """Map an ORM ApprovalStep to an ApprovalStepResponse."""
        return ApprovalStepResponse(
            id=step.id,
            approval_request_id=step.approval_request_id,
            approver_id=step.approver_id,
            level=step.level,
            status=step.status,
            comment=step.comment,
            decided_at=step.decided_at,
        )

    @staticmethod
    def _request_to_response(request: ApprovalRequest) -> ApprovalResponse:
        """Map an ORM ApprovalRequest to an ApprovalResponse."""
        return ApprovalResponse(
            id=request.id,
            transaction_id=request.transaction_id,
            invoice_id=request.invoice_id,
            vat_return_id=request.vat_return_id,
            status=request.status,
            requested_by=request.requested_by,
            current_level=request.current_level,
            total_levels=request.total_levels,
            reason=request.reason,
            threshold_amount=request.threshold_amount,
            approval_mode=request.approval_mode or "single",
            solo_approver=bool(request.solo_approver),
            steps=[
                ApprovalService._step_to_response(s)
                for s in (request.steps or [])
            ],
            created_at=request.created_at,
            updated_at=request.updated_at,
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @staticmethod
    async def _approval_entity_id(
        db: AsyncSession, data: ApprovalCreate
    ) -> uuid.UUID | None:
        """The entity an approval belongs to (T3/T6).

        ``ApprovalRequest`` is ``EntityScoped``. When the request is created
        inside an entity-scoped route the tenancy loader binds the entity and
        filters reads by it — so a NULL stamp makes the row invisible to the
        very service that just created it (``auto_approve`` then raises
        ``ApprovalNotFound`` on a request that exists). Resolve the source
        document's entity first, then the request's bound scope.
        """
        lookups = (
            (Transaction, data.transaction_id),
            (Invoice, data.invoice_id),
            (VatReturn, data.vat_return_id),
        )
        for model, key in lookups:
            if key is None:
                continue
            row = await db.get(model, key)
            entity_id = getattr(row, "entity_id", None) if row is not None else None
            # Only a real UUID is an entity: a mocked/stubbed row must not
            # turn into one, and the scope fallback below is the honest answer.
            if isinstance(entity_id, uuid.UUID):
                return entity_id
        return current_entity_scope.get()

    @staticmethod
    async def create_request(
        db: AsyncSession,
        data: ApprovalCreate,
        requested_by: uuid.UUID,
    ) -> ApprovalResponse:
        """Create a new approval request with the levels the account can meet.

        The level count comes from :meth:`resolve_plan`: the policy, the
        amount tier, and the number of independent approvers, whichever is
        smallest. Steps are always created — a request without them cannot be
        approved at all.
        """
        plan = await ApprovalService.resolve_plan(
            db, data.threshold_amount, requested_by
        )
        entity_id = await ApprovalService._approval_entity_id(db, data)

        approval_request = ApprovalRequest(
            entity_id=entity_id,
            transaction_id=data.transaction_id,
            invoice_id=data.invoice_id,
            vat_return_id=data.vat_return_id,
            status="pending",
            requested_by=requested_by,
            current_level=1,
            total_levels=plan.levels,
            approval_mode=plan.mode,
            solo_approver=plan.solo_approver,
            reason=data.reason,
            threshold_amount=data.threshold_amount,
        )
        db.add(approval_request)
        await db.flush()  # Get approval_request.id

        # Create steps for each level
        for level in range(1, plan.levels + 1):
            step = ApprovalStep(
                approval_request_id=approval_request.id,
                approver_id=None,
                level=level,
                status="pending",
                comment=None,
                decided_at=None,
            )
            db.add(step)

        await db.commit()

        # No human decision is required below the approval threshold.
        if plan.auto_approve:
            return await ApprovalService.auto_approve(
                db,
                approval_request.id,
                reason=(
                    "No approval required — the amount is below the approval "
                    "threshold"
                ),
            )

        # A SOLO request has exactly one possible decision: the requester's
        # own. Leaving it pending asks a question only they can answer, and
        # the answer is already implied by the click that raised it — the
        # account cannot produce a second signature. Decide it now and record
        # it honestly (solo_approver + the requester as the approver), so the
        # audit trail shows a self-authorised payment rather than a request
        # that never completes.
        #
        # ... but only for someone who could decide a level at all. A role
        # that may not approve (a viewer) must not acquire that power by being
        # the only user on the account; the request stays pending, which is
        # the same wall approve_step would put up.
        if plan.solo_approver:
            requester = await db.get(User, requested_by)
            if requester is not None and requester.role in APPROVER_ROLES:
                return await ApprovalService.auto_approve(
                    db,
                    approval_request.id,
                    reason=(
                        "Self-authorised — this book has a single signer; "
                        "recorded as the one required decision"
                    ),
                    approver_id=requested_by,
                )

        await db.refresh(approval_request, attribute_names=["steps"])
        return ApprovalService._request_to_response(approval_request)

    @staticmethod
    async def get_pending_approvals(
        db: AsyncSession,
        user_id: uuid.UUID,
    ) -> list[ApprovalResponse]:
        """Get all pending approval requests awaiting this user's approval.

        Returns requests where the current_level step is pending and the
        user's role is allowed for that level.
        """
        # Get user role
        user_stmt = select(User).where(User.id == user_id)
        user_result = await db.execute(user_stmt)
        user = user_result.scalar_one_or_none()
        if user is None:
            return []

        user_role = user.role

        # Load all pending requests with their steps
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.status == "pending")
            .options(selectinload(ApprovalRequest.steps))
            .order_by(ApprovalRequest.created_at.desc())
        )
        result = await db.execute(stmt)
        requests = result.scalars().all()

        # Filter: only return requests where user's role can approve the current level
        pending: list[ApprovalResponse] = []
        for req in requests:
            allowed_roles = LEVEL_ROLES.get(req.current_level)
            if allowed_roles and user_role in allowed_roles:
                pending.append(ApprovalService._request_to_response(req))

        return pending

    @staticmethod
    async def approve_step(
        db: AsyncSession,
        approval_id: uuid.UUID,
        user_id: uuid.UUID,
        comment: Optional[str] = None,
    ) -> ApprovalResponse:
        """Approve the current level of an approval request.

        Moves to the next level if available, otherwise marks request as fully approved.
        """
        # Load request with steps
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
        )
        result = await db.execute(stmt)
        approval_request = result.scalar_one_or_none()

        if approval_request is None:
            raise ApprovalNotFoundError(approval_id)

        if approval_request.status != "pending":
            raise RequestNotPendingError(approval_id, approval_request.status)

        # Get user role
        user_stmt = select(User).where(User.id == user_id)
        user_result = await db.execute(user_stmt)
        user = user_result.scalar_one_or_none()
        if user is None:
            raise ApprovalServiceError(f"User '{user_id}' not found", status_code=404)

        # Distinct approvers: one user cannot satisfy two levels (review
        # finding 19). The requester is normally excluded too — but when
        # nobody else could decide, excluding them leaves the request
        # undecidable, which is the dead end this rule must not create.
        if any(
            step.status == "approved" and step.approver_id == user_id
            for step in (approval_request.steps or [])
        ):
            raise ApprovalServiceError(
                "this user has already approved an earlier level", status_code=403
            )
        if user_id == approval_request.requested_by:
            others = await ApprovalService.count_available_approvers(
                db, {approval_request.requested_by}
            )
            if others > 0:
                raise ApprovalServiceError(
                    "the requester cannot approve their own request", status_code=403
                )
            # Sole user: their own decision is the only one available, and the
            # request records that rather than implying a second signature.
            approval_request.solo_approver = True

        # Role hierarchy: the level needs AT LEAST its lowest role, so an
        # owner or admin is never locked out of a lower level.
        from src.middleware.auth import ROLE_HIERARCHY, has_permission

        allowed_roles = LEVEL_ROLES.get(approval_request.current_level)
        if allowed_roles:
            minimum = min(
                allowed_roles, key=lambda r: ROLE_HIERARCHY.get(r, -1)
            )
            if not has_permission(user.role, minimum):
                raise InsufficientRoleError(
                    approval_request.current_level,
                    user.role,
                    allowed_roles,
                )

        # Find the current level step
        current_step = None
        for step in approval_request.steps or []:
            if step.level == approval_request.current_level:
                current_step = step
                break

        if current_step is None:
            raise StepNotFoundError(approval_id, approval_request.current_level)

        if current_step.status != "pending":
            raise AlreadyDecidedError(
                approval_id,
                approval_request.current_level,
                current_step.status,
            )

        # Update step
        current_step.approver_id = user_id
        current_step.status = "approved"
        current_step.comment = comment
        current_step.decided_at = datetime.now(timezone.utc)

        # Advance to next level, or finish — and never leave a requirement
        # that nobody can satisfy. If the remaining levels outnumber the
        # distinct approvers left, the request is completed here and the
        # shortfall is recorded, rather than stranding the transaction.
        if approval_request.current_level >= approval_request.total_levels:
            approval_request.status = "approved"
        else:
            already_approved = {
                step.approver_id
                for step in (approval_request.steps or [])
                if step.status == "approved"
            }
            excluded = {user_id} | already_approved
            if approval_request.requested_by:
                excluded.add(approval_request.requested_by)
            remaining_levels = approval_request.total_levels - approval_request.current_level
            available = await ApprovalService.count_available_approvers(db, excluded)

            if available < remaining_levels:
                approval_request.total_levels = approval_request.current_level
                approval_request.solo_approver = True
                for step in list(approval_request.steps or []):
                    if step.level > approval_request.current_level:
                        await db.delete(step)
                approval_request.status = "approved"
            else:
                approval_request.current_level += 1

        await db.commit()
        await db.refresh(approval_request, attribute_names=["steps"])
        return ApprovalService._request_to_response(approval_request)

    @staticmethod
    async def reject_step(
        db: AsyncSession,
        approval_id: uuid.UUID,
        user_id: uuid.UUID,
        comment: Optional[str] = None,
    ) -> ApprovalResponse:
        """Reject the current level of an approval request.

        Sets the request status to 'rejected' and cancels all remaining steps.
        """
        # Load request with steps
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
        )
        result = await db.execute(stmt)
        approval_request = result.scalar_one_or_none()

        if approval_request is None:
            raise ApprovalNotFoundError(approval_id)

        if approval_request.status != "pending":
            raise RequestNotPendingError(approval_id, approval_request.status)

        # Get user role
        user_stmt = select(User).where(User.id == user_id)
        user_result = await db.execute(user_stmt)
        user = user_result.scalar_one_or_none()
        if user is None:
            raise ApprovalServiceError(f"User '{user_id}' not found", status_code=404)

        # Rejecting must never be harder than approving: it is the escape
        # hatch. Same rule as approve_step — the level needs AT LEAST its
        # lowest role, so an owner or admin can always refuse — and the
        # requester can always withdraw their own request.
        from src.middleware.auth import ROLE_HIERARCHY, has_permission

        allowed_roles = LEVEL_ROLES.get(approval_request.current_level)
        if allowed_roles and user_id != approval_request.requested_by:
            minimum = min(allowed_roles, key=lambda r: ROLE_HIERARCHY.get(r, -1))
            if not has_permission(user.role, minimum):
                raise InsufficientRoleError(
                    approval_request.current_level,
                    user.role,
                    allowed_roles,
                )

        # Find the current level step
        current_step = None
        for step in approval_request.steps or []:
            if step.level == approval_request.current_level:
                current_step = step
                break

        if current_step is None:
            raise StepNotFoundError(approval_id, approval_request.current_level)

        if current_step.status != "pending":
            raise AlreadyDecidedError(
                approval_id,
                approval_request.current_level,
                current_step.status,
            )

        # Update current step to rejected
        current_step.approver_id = user_id
        current_step.status = "rejected"
        current_step.comment = comment
        current_step.decided_at = datetime.now(timezone.utc)

        # Mark request as rejected, cancel remaining pending steps
        approval_request.status = "rejected"
        for step in approval_request.steps or []:
            if step.status == "pending":
                step.status = "cancelled"
                step.decided_at = datetime.now(timezone.utc)

        await db.commit()
        await db.refresh(approval_request, attribute_names=["steps"])
        return ApprovalService._request_to_response(approval_request)

    @staticmethod
    async def auto_approve(
        db: AsyncSession,
        approval_id: uuid.UUID,
        *,
        reason: str = "No approval required — the amount is below the approval threshold",
        approver_id: uuid.UUID | None = None,
    ) -> ApprovalResponse:
        """Approve an approval request without a separate decision.

        Two callers, both honest about why: an amount below the approval
        threshold (no decision is required), and a SOLO request (the book has
        one signer, so the requester's own click is the only possible
        decision). ``reason`` is recorded on every step, and ``approver_id``
        names the person whose decision it was — the requester, for a solo
        request.

        Marks the request as 'approved' and all steps as 'approved'.
        """
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
        )
        result = await db.execute(stmt)
        approval_request = result.scalar_one_or_none()

        if approval_request is None:
            raise ApprovalNotFoundError(approval_id)

        now = datetime.now(timezone.utc)
        approval_request.status = "approved"

        for step in approval_request.steps or []:
            if step.status == "pending":
                step.status = "approved"
                step.comment = reason
                step.approver_id = approver_id
                step.decided_at = now

        await db.commit()
        await db.refresh(approval_request, attribute_names=["steps"])
        return ApprovalService._request_to_response(approval_request)

    @staticmethod
    async def get_request(
        db: AsyncSession,
        approval_id: uuid.UUID,
    ) -> Optional[ApprovalResponse]:
        """Get a single approval request by ID with all steps."""
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
        )
        result = await db.execute(stmt)
        approval_request = result.scalar_one_or_none()
        return (
            ApprovalService._request_to_response(approval_request)
            if approval_request
            else None
        )

    @staticmethod
    async def list_requests(
        db: AsyncSession,
        *,
        status_filter: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[ApprovalResponse], int]:
        """List all approval requests with optional status filter."""
        stmt = (
            select(ApprovalRequest)
            .options(selectinload(ApprovalRequest.steps))
        )

        if status_filter:
            stmt = stmt.where(ApprovalRequest.status == status_filter)

        # Count
        count_stmt = select(func.count()).select_from(stmt.subquery())
        count_result = await db.execute(count_stmt)
        total = count_result.scalar_one()

        # Fetch
        stmt = stmt.order_by(ApprovalRequest.created_at.desc()).offset(offset).limit(limit)
        result = await db.execute(stmt)
        requests = result.scalars().all()

        items = [ApprovalService._request_to_response(r) for r in requests]
        return items, total
