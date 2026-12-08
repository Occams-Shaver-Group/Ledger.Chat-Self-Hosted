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
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import and_, func, or_, select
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


class ApprovalPermissionError(ApprovalServiceError):
    """The requester may not mint an approval for the linked module."""

    def __init__(self, module: str, role: str) -> None:
        super().__init__(
            f"Role '{role}' may not request approval for {module}: "
            "the module's write permission is required",
            status_code=403,
        )


class LinkedEntityNotFoundError(ApprovalServiceError):
    """The request names a row that does not exist."""

    def __init__(self, kind: str, ident: uuid.UUID) -> None:
        super().__init__(f"Referenced {kind} '{ident}' not found", status_code=404)


class ApprovalAmountMismatchError(ApprovalServiceError):
    """The stated amount is not the amount on the referenced row."""

    def __init__(self, stated: int, actual: int) -> None:
        super().__init__(
            f"threshold_amount {stated} does not match the amount on the "
            f"referenced row ({actual}); the server resolves it from the row",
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


@dataclass(frozen=True)
class LinkedAmount:
    """The magnitude a request actually concerns, and the module that owns it.

    Read from the referenced row, never from the request body: the body is
    whatever the caller sent, and a request tiered from it is a request
    describing a different payment than the row it points at.
    """

    module: str
    amount_pence: int


def plan_levels(
    amount_pence: int,
    *,
    dual_enabled: bool = False,
    threshold_pence: int = AUTO_APPROVE_THRESHOLD,
    independent_approvers: int = 0,
) -> ApprovalPlan:
    """Decide what the account can and should require for this amount.

    Pure: no database, no session. The caller supplies the policy and the
    number of independent approvers, which is what makes the rule testable
    without inventing users.
    """
    amount = max(0, int(amount_pence))
    others = max(0, int(independent_approvers))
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

    return ApprovalPlan(
        levels=levels,
        auto_approve=auto_approve,
        solo_approver=solo_approver,
        mode="auto" if auto_approve else _mode_for_levels(levels),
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
        )

    # ------------------------------------------------------------------
    # The amount a request is really about (SEC: H4/H11)
    # ------------------------------------------------------------------

    @staticmethod
    def target_module(data: ApprovalCreate) -> Optional[str]:
        """Which module a request must hold write permission for, if any.

        The module follows the *field* the caller named, before any row is
        loaded: the permission answer must not depend on whether the row
        exists, or a caller could probe for rows by the status code.
        """
        if data.transaction_id is not None:
            return "transactions"
        if data.invoice_id is not None:
            return "invoices"
        if data.vat_return_id is not None:
            return "vat"
        return None

    @staticmethod
    def _assert_linked_scope(
        row: object,
        kind: str,
        ident: uuid.UUID,
        entity_id: Optional[uuid.UUID],
    ) -> None:
        """Refuse a linked row that is not in the caller's book.

        ``entity_id`` is the request's resolved company: ``None`` is the
        legacy NULL book, never "every company" — the same rule as
        ``CoaService._load_scoped_account`` and ``DocumentService._book_scope``.
        The equality is re-checked in Python so a session double that ignores
        the predicate cannot turn the guard into a no-op, and the refusal is
        the same 404 as a missing row so the error itself cannot be used to
        probe another company's ids.
        """
        if getattr(row, "entity_id", None) != entity_id:
            raise LinkedEntityNotFoundError(kind, ident)

    @staticmethod
    def _book_scope(entity_id: Optional[uuid.UUID]):
        """SQL predicate: the approval requests that belong to one book.

        ``ApprovalRequest`` has no company column of its own, so the book is
        derived from the row the request approves: a transaction, invoice or
        VAT return whose ``entity_id`` is the resolved scope. ``None`` is the
        legacy NULL book (``entity_id IS NULL``), never "every company" — an
        unreadable or omitted scope must never widen the queue to the whole
        deployment. A request that names no linked row at all belongs to no
        company, so it is part of the legacy book only.

        The caller's listing must use this in SQL: a request from another
        company is hidden, not refused, so the response never confirms that
        an id exists elsewhere.
        """
        if entity_id is None:
            tx_scope = Transaction.entity_id.is_(None)
            invoice_scope = Invoice.entity_id.is_(None)
            vat_scope = VatReturn.entity_id.is_(None)
        else:
            tx_scope = Transaction.entity_id == entity_id
            invoice_scope = Invoice.entity_id == entity_id
            vat_scope = VatReturn.entity_id == entity_id

        conditions = [
            ApprovalRequest.transaction_id.in_(
                select(Transaction.id).where(tx_scope)
            ),
            ApprovalRequest.invoice_id.in_(
                select(Invoice.id).where(invoice_scope)
            ),
            ApprovalRequest.vat_return_id.in_(
                select(VatReturn.id).where(vat_scope)
            ),
        ]
        if entity_id is None:
            # An unlinked request (a caller-stated threshold) has no company:
            # it is legacy-book data, never a scoped company's.
            conditions.append(
                and_(
                    ApprovalRequest.transaction_id.is_(None),
                    ApprovalRequest.invoice_id.is_(None),
                    ApprovalRequest.vat_return_id.is_(None),
                )
            )
        return or_(*conditions)

    @staticmethod
    async def linked_amount(
        db: AsyncSession,
        data: ApprovalCreate,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> Optional[LinkedAmount]:
        """Read the magnitude the referenced row actually carries.

        ``None`` means there is no amount to read: either the request names no
        entity at all — the documented policy exception, where the amount
        stays caller-supplied — or the session handed back something that is
        not a row. A named-but-missing row is refused rather than falling back
        to the caller's number.

        The row must belong to ``entity_id`` (the caller's resolved book);
        ``None`` matches only legacy NULL-scoped rows. A foreign row answers
        the same 404 as a missing one, so a caller holding another company's
        UUID learns neither its amount nor whether it exists.

        Foreign rows are translated at their stored rate, the same contract
        the posting gate uses (F64-3), so the threshold stored on the request
        and the magnitude checked at posting are the same unit.
        """
        from src.services import fx

        if data.transaction_id is not None:
            from src.models.transaction import Transaction

            entity = await db.get(Transaction, data.transaction_id)
            if entity is None:
                raise LinkedEntityNotFoundError("transaction", data.transaction_id)
            # A transaction whose amount/fx are not a real row's values (a
            # stubbed session cannot supply them) must not be turned into a
            # made-up magnitude; fall back to the stated amount, which the
            # posting gate still refuses to release beyond its own coverage
            # check. In production this branch only sees a Transaction.
            if not isinstance(entity, Transaction):
                return None
            ApprovalService._assert_linked_scope(
                entity, "transaction", data.transaction_id, entity_id
            )
            rate = getattr(entity, "exchange_rate_e8", None)
            amount = fx.translate(
                entity.total_amount or 0,
                rate if isinstance(rate, int) else None,
            )
            return LinkedAmount("transactions", abs(amount))

        if data.invoice_id is not None:
            from src.models.invoice import Invoice

            entity = await db.get(Invoice, data.invoice_id)
            if entity is None:
                raise LinkedEntityNotFoundError("invoice", data.invoice_id)
            if not isinstance(entity, Invoice):
                return None
            ApprovalService._assert_linked_scope(
                entity, "invoice", data.invoice_id, entity_id
            )
            rate = getattr(entity, "exchange_rate_e8", None)
            amount = fx.translate(
                entity.total or 0,
                rate if isinstance(rate, int) else None,
            )
            return LinkedAmount("invoices", abs(amount))

        if data.vat_return_id is not None:
            from src.models.vat import VatReturn

            entity = await db.get(VatReturn, data.vat_return_id)
            if entity is None:
                raise LinkedEntityNotFoundError("VAT return", data.vat_return_id)
            if not isinstance(entity, VatReturn):
                return None
            ApprovalService._assert_linked_scope(
                entity, "VAT return", data.vat_return_id, entity_id
            )
            # Box 5 is the net position in base currency: a repayment is as
            # large a movement as a payment, hence the magnitude.
            return LinkedAmount("vat", abs(entity.box5 or 0))

        return None

    @staticmethod
    def assert_may_request(actor: User, module: Optional[str]) -> None:
        """Refuse unless ``actor`` may write the module the request targets.

        Minting an approval is asking the account to release money out of a
        module's workflow, so it needs that module's write permission — a
        viewer may read transactions but may not raise one for approval.
        ``module`` is ``None`` for a direct request with no linked entity;
        that case is an explicit policy exception and is not gated here.
        """
        if module is None:
            return

        # Local import: the middleware imports this module's siblings, and the
        # check is only reached on the request path.
        from src.middleware.auth import check_module_permission

        if not check_module_permission(actor.role, module, "write"):
            raise ApprovalPermissionError(module, actor.role)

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
    async def create_request(
        db: AsyncSession,
        data: ApprovalCreate,
        requested_by: uuid.UUID,
        *,
        actor: Optional[User] = None,
        entity_id: Optional[uuid.UUID] = None,
    ) -> ApprovalResponse:
        """Create a new approval request with the levels the account can meet.

        The level count comes from :meth:`resolve_plan`: the policy, the
        amount tier, and the number of independent approvers, whichever is
        smallest. Steps are always created — a request without them cannot be
        approved at all.

        For a request linked to a transaction, invoice or VAT return the
        amount is the row's own magnitude, never the body's: the body is
        caller-supplied and a request tiered from it describes a different
        payment than the row it points at (H11). An HTTP caller that states a
        different amount is refused rather than silently corrected (H4) —
        ``actor`` is what distinguishes a caller (who must also hold the
        module's write permission) from the internal posting gate, which
        re-creates a request at posting and passes the magnitude it just
        computed.

        A request with no linked entity keeps the caller's amount: it names
        no row, so there is nothing to derive it from. That is an explicit
        policy exception, not an oversight.

        ``entity_id`` is the caller's resolved company. A linked row outside
        it answers 404, exactly like a missing row: approval is the control
        that releases money, so a foreign document must not be readable (its
        magnitude) or approvable through this book. ``None`` is the legacy
        NULL book, not "any company".
        """
        linked = await ApprovalService.linked_amount(
            db, data, entity_id=entity_id
        )

        if actor is not None:
            # Authorise before tiering: a role that may not write the module
            # must not mint its approval, whatever amount it states.
            module = (
                linked.module if linked else ApprovalService.target_module(data)
            )
            ApprovalService.assert_may_request(actor, module)

        if linked is not None:
            amount_pence = linked.amount_pence
            if actor is not None and data.threshold_amount != linked.amount_pence:
                raise ApprovalAmountMismatchError(
                    data.threshold_amount, linked.amount_pence
                )
        else:
            amount_pence = data.threshold_amount

        plan = await ApprovalService.resolve_plan(
            db, amount_pence, requested_by
        )

        approval_request = ApprovalRequest(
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
            threshold_amount=amount_pence,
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

        # Auto-approve if within auto-approve threshold
        if plan.auto_approve:
            return await ApprovalService.auto_approve(db, approval_request.id)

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
                        "Self-authorised — no other approver exists on this "
                        "account; recorded, not a second signature"
                    ),
                    approver_id=requested_by,
                )

        await db.refresh(approval_request, attribute_names=["steps"])
        return ApprovalService._request_to_response(approval_request)

    @staticmethod
    async def get_pending_approvals(
        db: AsyncSession,
        user_id: uuid.UUID,
        *,
        entity_id: Optional[uuid.UUID] = None,
    ) -> list[ApprovalResponse]:
        """Get all pending approval requests awaiting this user's approval.

        Returns requests where the current_level step is pending and the
        user's role is allowed for that level.

        ``entity_id`` is the caller's resolved company (round-5 finding
        54544a8c): the queue is scoped to that book, so a bookkeeper in one
        company is never shown the pending payments of another. ``None`` is
        the legacy NULL book, never "every company".
        """
        # Get user role
        user_stmt = select(User).where(User.id == user_id)
        user_result = await db.execute(user_stmt)
        user = user_result.scalar_one_or_none()
        if user is None:
            return []

        user_role = user.role

        # Load all pending requests of this book with their steps
        stmt = (
            select(ApprovalRequest)
            .where(
                ApprovalRequest.status == "pending",
                ApprovalService._book_scope(entity_id),
            )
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

        Kolega APR-2: the request row is locked (``FOR UPDATE``) for the
        read-decide-write, so two approvers clicking at the same moment
        cannot both observe a pending step and both decide it.
        """
        # Load request with steps — FOR UPDATE closes the read-then-write
        # race between two decisions on the same level.
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
            .with_for_update()
            .execution_options(populate_existing=True)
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

        Kolega APR-2: same row lock as :meth:`approve_step` — a reject racing
        an approve must not both decide the same level.
        """
        # Load request with steps — FOR UPDATE closes the read-then-write
        # race between a decision and a concurrent one.
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
            .with_for_update()
            .execution_options(populate_existing=True)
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
        reason: str = "Auto-approved — below £500 threshold",
        approver_id: uuid.UUID | None = None,
    ) -> ApprovalResponse:
        """Approve an approval request without a separate decision.

        Two callers, both honest about why: an amount below the auto-approve
        line, and a SOLO request (no other approver exists, so the requester's
        own click is the only possible decision). ``reason`` is recorded on
        every step, and ``approver_id`` names the person whose decision it was
        — the requester, for a solo request.

        Marks the request as 'approved' and all steps as 'approved'.

        Same row lock and pending guard as :meth:`approve_step` /
        :meth:`reject_step` (Kolega SEC-R4): a decision that was already
        taken — especially a rejection — must not be reversible by an
        auto-approval that read the row before the decision committed, and a
        rejected/cancelled request must not be resurrected by id.
        """
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        result = await db.execute(stmt)
        approval_request = result.scalar_one_or_none()

        if approval_request is None:
            raise ApprovalNotFoundError(approval_id)

        if approval_request.status != "pending":
            raise RequestNotPendingError(approval_id, approval_request.status)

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
        *,
        actor: Optional[User] = None,
    ) -> Optional[ApprovalResponse]:
        """Get a single approval request by ID with all steps.

        Kolega APR-1: the detail is not public to every authenticated user.
        When ``actor`` is given, the request is visible to its requester, to
        anyone who has decided a level, to a role that could decide the
        current level (the same predicate ``pending`` uses, so the list and
        the detail agree), and to owner/admin. Anyone else gets ``None`` —
        the route answers 404, indistinguishable from a missing id.
        """
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalRequest.id == approval_id)
            .options(selectinload(ApprovalRequest.steps))
        )
        result = await db.execute(stmt)
        approval_request = result.scalar_one_or_none()
        if approval_request is None:
            return None
        if actor is not None:
            role = getattr(actor, "role", None)
            if role not in ("owner", "admin"):
                participants = {approval_request.requested_by}
                participants.update(
                    step.approver_id
                    for step in (approval_request.steps or [])
                    if step.approver_id is not None
                )
                decidable = LEVEL_ROLES.get(approval_request.current_level, ())
                if getattr(actor, "id", None) not in participants and (
                    role not in decidable
                ):
                    return None
        return ApprovalService._request_to_response(approval_request)

    @staticmethod
    async def list_requests(
        db: AsyncSession,
        *,
        status_filter: Optional[str] = None,
        limit: int = 50,
        offset: int = 0,
        entity_id: Optional[uuid.UUID] = None,
    ) -> tuple[list[ApprovalResponse], int]:
        """List the approval requests of one book, with an optional status filter.

        ``entity_id`` is the caller's resolved company (round-5 finding
        54544a8c). Requests are scoped by the row they approve — a
        transaction, invoice or VAT return in that book — because the request
        row itself carries no company column. ``None`` is the legacy NULL
        book, never "every company"; another company's requests are hidden,
        so the listing cannot be used to discover their ids.
        """
        stmt = (
            select(ApprovalRequest)
            .where(ApprovalService._book_scope(entity_id))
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
