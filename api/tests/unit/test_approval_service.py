"""Unit tests for ApprovalService with mocked DB session."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.approval import ApprovalRequest, ApprovalSettings, ApprovalStep
from src.models.user import User
from src.services.approval_service import (
    AlreadyDecidedError,
    ApprovalNotFoundError,
    ApprovalService,
    ApprovalServiceError,
    InsufficientRoleError,
    RequestNotPendingError,
    StepNotFoundError,
    calculate_levels,
    plan_levels,
)
from src.validators.approval import ApprovalCreate
from tests.conftest import NOW
from src.tenancy.scope_enforcement import entity_scope


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_db() -> AsyncMock:
    """Return an AsyncMock that simulates an async SQLAlchemy session."""
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()

    async def _refresh(obj: object, **kwargs: object) -> None:
        if hasattr(obj, "id") and obj.id is None:
            obj.id = uuid.uuid4()
        if hasattr(obj, "created_at") and obj.created_at is None:
            obj.created_at = NOW
        if hasattr(obj, "updated_at") and obj.updated_at is None:
            obj.updated_at = NOW
        # Populate steps for ApprovalRequest (created in create_request but
        # only "attached" via db.add — the mock can't track that).
        # Test callers should set steps manually before refresh if needed.

    db.refresh = _refresh
    return db


def set_policy(
    db: AsyncMock,
    *,
    dual: bool = False,
    threshold: int = 50000,
    approvers: int = 0,
) -> ApprovalSettings:
    """Prime the mocked session's two policy lookups.

    ``approvers`` is the number of users *besides the requester* who could
    decide a level. The service reads it with ``db.scalar`` and the settings
    with ``db.get``; anything left unset answers as a MagicMock, which would
    make the policy meaningless in the test rather than wrong.
    """
    settings = ApprovalSettings(
        id=1,
        dual_approval_enabled=dual,
        dual_approval_threshold_pence=threshold,
    )
    def _get(model, ident=None, *args, **kwargs):
        # The service loads ApprovalSettings, and (since the solo fix) the
        # requester's User row to check the role may approve at all.
        if getattr(model, "__name__", "") == "User":
            return SimpleNamespace(id=ident, role="bookkeeper", is_active=True)
        return settings

    db.get = AsyncMock(side_effect=_get)
    db.scalar = AsyncMock(return_value=approvers)
    return settings


@pytest.fixture
def bookkeeper() -> User:
    return User(
        id=uuid.uuid4(),
        email="bk@example.com",
        hashed_password="hash",
        display_name="Bookkeeper",
        role="bookkeeper",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def accountant() -> User:
    return User(
        id=uuid.uuid4(),
        email="acc@example.com",
        hashed_password="hash",
        display_name="Accountant",
        role="accountant",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def admin() -> User:
    return User(
        id=uuid.uuid4(),
        email="admin@example.com",
        hashed_password="hash",
        display_name="Admin",
        role="admin",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def viewer() -> User:
    return User(
        id=uuid.uuid4(),
        email="viewer@example.com",
        hashed_password="hash",
        display_name="Viewer",
        role="viewer",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def owner() -> User:
    """The sole user of the account in the live defect."""
    return User(
        id=uuid.uuid4(),
        email="owner@example.com",
        hashed_password="hash",
        display_name="Owner",
        role="owner",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# Helper: build a mock DB that returns a known request + user
# ---------------------------------------------------------------------------

def _setup_mock_db_for_workflow(
    mock_db: AsyncMock,
    req: ApprovalRequest,
    user: User,
) -> None:
    """Configure mock_db.execute to return req then user."""
    mock_req = MagicMock()
    mock_req.scalar_one_or_none.return_value = req
    mock_user = MagicMock()
    mock_user.scalar_one_or_none.return_value = user
    mock_db.execute = AsyncMock(side_effect=[mock_req, mock_user])


# ---------------------------------------------------------------------------
# calculate_levels
# ---------------------------------------------------------------------------

def test_calculate_levels_auto_approve() -> None:
    """Amount < £500 should return 1 level (auto-approve)."""
    assert calculate_levels(0) == 1
    assert calculate_levels(10000) == 1
    assert calculate_levels(49999) == 1


def test_calculate_levels_two_levels() -> None:
    """Amount between £500 and £2,000 should return 2 levels."""
    assert calculate_levels(50000) == 2
    assert calculate_levels(100000) == 2
    assert calculate_levels(200000) == 2


def test_calculate_levels_three_levels() -> None:
    """Amount > £2,000 should return 3 levels."""
    assert calculate_levels(200001) == 3
    assert calculate_levels(500000) == 3


# ---------------------------------------------------------------------------
# create_request — auto-approve (below £500)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_request_auto_approve_below_threshold(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """Amount < £500 should auto-approve.

    create_request calls auto_approve which calls execute to reload the
    request.  We must prime that execute to return the request.
    """
    REQ_ID = uuid.uuid4()
    set_policy(mock_db, dual=False)

    # Build the request that auto_approve will "reload"
    req = ApprovalRequest(
        id=REQ_ID,
        transaction_id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=1,
        requested_by=bookkeeper.id,
        threshold_amount=10000,
        reason="Auto test",
        created_at=NOW,
        updated_at=NOW,
    )
    s1 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=REQ_ID,
        level=1, status="pending",
    )
    req.steps = [s1]

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = req
    mock_db.execute = AsyncMock(return_value=mock_result)

    # Monkey-patch refresh to populate steps
    orig_refresh = mock_db.refresh

    async def _refresh(obj: object, **kwargs: object) -> None:
        if isinstance(obj, ApprovalRequest):
            obj.id = REQ_ID
            obj.created_at = NOW
            obj.updated_at = NOW
            obj.steps = req.steps
        await orig_refresh(obj, **kwargs)

    mock_db.refresh = _refresh

    data = ApprovalCreate(
        transaction_id=req.transaction_id,
        threshold_amount=10000,
        reason="Auto test",
    )

    result = await ApprovalService.create_request(mock_db, data, bookkeeper.id)

    assert result.status == "approved"
    assert result.total_levels == 1
    assert result.current_level == 1
    assert len(result.steps) == 1
    assert result.steps[0].status == "approved"


# ---------------------------------------------------------------------------
# create_request — multi-level
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_create_request_two_levels(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """Dual approval on, two independent approvers: £500-£2,000 needs 2 levels.

    create_request does NOT call auto_approve for amounts >= 50000.
    It only does commit + refresh. The refresh must populate steps.
    """
    REQ_ID = uuid.uuid4()
    set_policy(mock_db, dual=True, approvers=2)

    # Build the steps that should be "created" by the service
    s1 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=REQ_ID,
        level=1, status="pending",
    )
    s2 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=REQ_ID,
        level=2, status="pending",
    )

    # No execute call needed for create_request without auto_approve
    mock_db.execute = AsyncMock()

    async def _refresh(obj: object, **kwargs: object) -> None:
        if isinstance(obj, ApprovalRequest):
            obj.id = REQ_ID
            obj.created_at = NOW
            obj.updated_at = NOW
            obj.steps = [s1, s2]

    mock_db.refresh = _refresh

    data = ApprovalCreate(
        transaction_id=uuid.uuid4(),
        threshold_amount=100000,
        reason="Test 2-level",
    )

    result = await ApprovalService.create_request(mock_db, data, bookkeeper.id)

    assert result.status == "pending"
    assert result.total_levels == 2
    assert result.current_level == 1
    assert len(result.steps) == 2


@pytest.mark.asyncio
async def test_create_request_three_levels(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """Dual approval on, three independent approvers: > £2,000 needs 3 levels."""
    REQ_ID = uuid.uuid4()
    set_policy(mock_db, dual=True, approvers=3)

    s1 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=REQ_ID,
        level=1, status="pending",
    )
    s2 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=REQ_ID,
        level=2, status="pending",
    )
    s3 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=REQ_ID,
        level=3, status="pending",
    )

    mock_db.execute = AsyncMock()

    async def _refresh(obj: object, **kwargs: object) -> None:
        if isinstance(obj, ApprovalRequest):
            obj.id = REQ_ID
            obj.created_at = NOW
            obj.updated_at = NOW
            obj.steps = [s1, s2, s3]

    mock_db.refresh = _refresh

    data = ApprovalCreate(
        transaction_id=uuid.uuid4(),
        threshold_amount=500000,
        reason="Test 3-level",
    )

    result = await ApprovalService.create_request(mock_db, data, bookkeeper.id)

    assert result.status == "pending"
    assert result.total_levels == 3
    assert result.current_level == 1
    assert len(result.steps) == 3


# ---------------------------------------------------------------------------
# get_pending_approvals
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_pending_approvals(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """Should return pending requests where user's role can approve current level."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=100000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(),
            approval_request_id=req.id,
            level=1,
            status="pending",
        ),
    ]

    mock_user_result = MagicMock()
    mock_user_result.scalar_one_or_none.return_value = bookkeeper
    mock_req_result = MagicMock()
    mock_req_result.scalars.return_value.all.return_value = [req]
    mock_db.execute = AsyncMock(side_effect=[mock_user_result, mock_req_result])

    results = await ApprovalService.get_pending_approvals(mock_db, bookkeeper.id)
    assert len(results) == 1
    assert results[0].status == "pending"

    # Viewer should get empty (not allowed for level 1)
    v = User(
        id=uuid.uuid4(), email="v@x.com", hashed_password="h",
        display_name="V", role="viewer", is_active=True,
        created_at=NOW, updated_at=NOW,
    )
    mock_user_result.scalar_one_or_none.return_value = v
    mock_db.execute = AsyncMock(side_effect=[mock_user_result, mock_req_result])
    results2 = await ApprovalService.get_pending_approvals(mock_db, uuid.uuid4())
    assert len(results2) == 0


# ---------------------------------------------------------------------------
# approve_step
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_approve_step_success(
    mock_db: AsyncMock,
    accountant: User,
) -> None:
    """Should approve current level and advance."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=100000,
        created_at=NOW,
        updated_at=NOW,
    )
    step = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=1, status="pending",
    )
    req.steps = [
        step,
        ApprovalStep(
            id=uuid.uuid4(), approval_request_id=req.id,
            level=2, status="pending",
        ),
    ]

    _setup_mock_db_for_workflow(mock_db, req, accountant)
    # Two independent approvers exist, so level 2 really is decidable.
    set_policy(mock_db, dual=True, approvers=2)

    result = await ApprovalService.approve_step(
        mock_db, req.id, accountant.id, "LGTM"
    )

    assert result.status == "pending"
    assert result.current_level == 2
    assert step.status == "approved"
    assert step.approver_id == accountant.id


@pytest.mark.asyncio
async def test_approve_step_final_level(
    mock_db: AsyncMock,
    admin: User,
) -> None:
    """Approving the last level should mark request as fully approved."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=2,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=100000,
        created_at=NOW,
        updated_at=NOW,
    )
    step2 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=2, status="pending",
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(), approval_request_id=req.id,
            level=1, status="approved", approver_id=uuid.uuid4(),
        ),
        step2,
    ]

    _setup_mock_db_for_workflow(mock_db, req, admin)

    result = await ApprovalService.approve_step(
        mock_db, req.id, admin.id, "Approved"
    )
    assert result.status == "approved"


@pytest.mark.asyncio
async def test_approve_step_not_found(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """Should raise ApprovalNotFoundError."""
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(ApprovalNotFoundError):
        await ApprovalService.approve_step(mock_db, uuid.uuid4(), bookkeeper.id)


@pytest.mark.asyncio
async def test_approve_step_not_pending(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """Should raise RequestNotPendingError if already approved/rejected."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="approved",
        current_level=1,
        total_levels=1,
        requested_by=uuid.uuid4(),
        threshold_amount=10000,
        created_at=NOW,
        updated_at=NOW,
    )

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = req
    mock_db.execute = AsyncMock(return_value=mock_result)

    with pytest.raises(RequestNotPendingError) as exc:
        await ApprovalService.approve_step(mock_db, req.id, bookkeeper.id)
    assert exc.value.status_code == 422


@pytest.mark.asyncio
async def test_approve_step_insufficient_role(
    mock_db: AsyncMock,
    viewer: User,
) -> None:
    """Viewer should not be able to approve level 1."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=100000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(), approval_request_id=req.id,
            level=1, status="pending",
        ),
    ]

    _setup_mock_db_for_workflow(mock_db, req, viewer)

    with pytest.raises(InsufficientRoleError) as exc:
        await ApprovalService.approve_step(mock_db, req.id, viewer.id)
    assert exc.value.status_code == 403


# ---------------------------------------------------------------------------
# reject_step
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_reject_step_success(
    mock_db: AsyncMock,
    accountant: User,
) -> None:
    """Should reject current level and cancel request."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=100000,
        created_at=NOW,
        updated_at=NOW,
    )
    step1 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=1, status="pending",
    )
    step2 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=2, status="pending",
    )
    req.steps = [step1, step2]

    _setup_mock_db_for_workflow(mock_db, req, accountant)

    result = await ApprovalService.reject_step(
        mock_db, req.id, accountant.id, "Not valid"
    )

    assert result.status == "rejected"
    assert step1.status == "rejected"
    assert step2.status == "cancelled"


# ---------------------------------------------------------------------------
# auto_approve
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_auto_approve(mock_db: AsyncMock) -> None:
    """Should mark request and all steps as approved."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=1,
        requested_by=uuid.uuid4(),
        threshold_amount=10000,
        created_at=NOW,
        updated_at=NOW,
    )
    step = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=1, status="pending",
    )
    req.steps = [step]

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = req
    mock_db.execute = AsyncMock(return_value=mock_result)

    result = await ApprovalService.auto_approve(mock_db, req.id)

    assert result.status == "approved"
    assert step.status == "approved"
    assert step.comment == (
        "No approval required — the amount is below the approval threshold"
    )


# ---------------------------------------------------------------------------
# get_request
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_get_request_found(mock_db: AsyncMock) -> None:
    """Should return approval request when found."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=100000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = []

    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = req
    mock_db.execute = AsyncMock(return_value=mock_result)

    result = await ApprovalService.get_request(mock_db, req.id)
    assert result is not None
    assert result.status == "pending"


@pytest.mark.asyncio
async def test_get_request_not_found(mock_db: AsyncMock) -> None:
    """Should return None for non-existent request."""
    mock_result = MagicMock()
    mock_result.scalar_one_or_none.return_value = None
    mock_db.execute = AsyncMock(return_value=mock_result)

    result = await ApprovalService.get_request(mock_db, uuid.uuid4())
    assert result is None


# ---------------------------------------------------------------------------
# The policy: what the account can require, and what it must not
#
# The live defect these cover: £1,500 with one user produced a 2-level request
# the only user was forbidden to approve, so the transaction could never post.
# ---------------------------------------------------------------------------

def test_plan_levels_single_user_is_solo() -> None:
    """One user, dual off: one level, and that user supplies the decision."""
    plan = plan_levels(150000, dual_enabled=False, independent_approvers=0)
    assert plan.levels == 1
    assert plan.auto_approve is False
    assert plan.solo_approver is True
    assert plan.mode == "self_authorised"


def test_plan_levels_dual_on_two_approvers_is_two_levels() -> None:
    plan = plan_levels(150000, dual_enabled=True, independent_approvers=2)
    assert plan.levels == 2
    assert plan.solo_approver is False
    assert plan.mode == "dual"


def test_plan_levels_caps_at_the_approvers_that_exist() -> None:
    """Dual on, but only one other user: a second signature does not exist."""
    plan = plan_levels(150000, dual_enabled=True, independent_approvers=1)
    assert plan.levels == 1
    assert plan.solo_approver is False  # the other user decides, not the requester
    assert plan.mode == "single"


def test_plan_levels_threshold_gates_dual_control() -> None:
    """Above the threshold is what starts the tiering, not the amount alone."""
    below = plan_levels(
        150000, dual_enabled=True, threshold_pence=250000, independent_approvers=2
    )
    assert below.levels == 1
    assert below.auto_approve is False

    above = plan_levels(
        260000, dual_enabled=True, threshold_pence=250000, independent_approvers=2
    )
    assert above.levels == 2


def test_plan_levels_threshold_below_the_auto_line_still_bites() -> None:
    """A £100 threshold means £150 needs approval, not an auto-approval."""
    plan = plan_levels(
        15000, dual_enabled=True, threshold_pence=10000, independent_approvers=2
    )
    assert plan.levels == 2
    assert plan.auto_approve is False


def test_plan_levels_low_amount_auto_approves() -> None:
    plan = plan_levels(40000, dual_enabled=True, independent_approvers=3)
    assert plan.auto_approve is True
    assert plan.levels == 1
    assert plan.mode == "not_required"


def test_plan_levels_single_signer_ignores_generated_demo_users() -> None:
    """The sandbox trial has one human however many user rows it creates."""
    plan = plan_levels(
        250000,
        dual_enabled=False,
        independent_approvers=3,
        single_signer=True,
    )
    assert plan.levels == 1
    assert plan.solo_approver is True
    assert plan.mode == "self_authorised"


@pytest.mark.asyncio
async def test_create_request_single_user_decides_the_only_possible_decision(
    mock_db: AsyncMock,
    bookkeeper: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The live case: sole user requesting £1,500 must not be left pending.

    The only possible approver is the requester, so the request is created
    and immediately decided (``auto_approve``) with the self-authorisation
    reason and the requester recorded as the approver. A pending request
    would be a question nobody else can answer — the £1,020-invoice defect.
    """
    REQ_ID = uuid.uuid4()
    set_policy(mock_db, dual=False, approvers=0)
    mock_db.execute = AsyncMock()

    decided: dict[str, object] = {}

    async def _auto_approve(db: object, approval_id: uuid.UUID, **kwargs: object):
        decided["approval_id"] = approval_id
        decided["reason"] = kwargs.get("reason")
        decided["approver_id"] = kwargs.get("approver_id")
        return SimpleNamespace(status="approved", total_levels=1, solo_approver=True)

    monkeypatch.setattr(
        ApprovalService, "auto_approve", staticmethod(_auto_approve)
    )

    result = await ApprovalService.create_request(
        mock_db,
        ApprovalCreate(transaction_id=uuid.uuid4(), threshold_amount=150000),
        bookkeeper.id,
    )

    assert result.status == "approved"
    assert result.total_levels == 1
    # ... decided as the requester's own, and said so.
    assert decided["approver_id"] == bookkeeper.id
    assert "Self-authorised" in str(decided["reason"])

@pytest.mark.asyncio
async def test_approve_step_allows_the_requester_when_sole_user(
    mock_db: AsyncMock,
    owner: User,
) -> None:
    """With nobody else able to decide, the requester's decision is the one."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=1,
        requested_by=owner.id,
        threshold_amount=150000,
        approval_mode="single",
        created_at=NOW,
        updated_at=NOW,
    )
    step = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=1, status="pending",
    )
    req.steps = [step]

    _setup_mock_db_for_workflow(mock_db, req, owner)
    set_policy(mock_db, approvers=0)

    result = await ApprovalService.approve_step(mock_db, req.id, owner.id, "self")

    assert result.status == "approved"
    assert result.solo_approver is True
    assert step.approver_id == owner.id


@pytest.mark.asyncio
async def test_approve_step_refuses_the_requester_when_someone_else_exists(
    mock_db: AsyncMock,
    owner: User,
) -> None:
    """Independence still wins whenever an independent approver is available."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=1,
        requested_by=owner.id,
        threshold_amount=150000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(), approval_request_id=req.id,
            level=1, status="pending",
        )
    ]

    _setup_mock_db_for_workflow(mock_db, req, owner)
    set_policy(mock_db, approvers=1)

    with pytest.raises(ApprovalServiceError) as exc:
        await ApprovalService.approve_step(mock_db, req.id, owner.id)

    assert exc.value.status_code == 403
    assert "cannot approve their own request" in exc.value.message


@pytest.mark.asyncio
async def test_approve_step_caps_a_request_nobody_can_finish(
    mock_db: AsyncMock,
    accountant: User,
) -> None:
    """A legacy 2-level request with no second approver completes, not strands."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=uuid.uuid4(),
        threshold_amount=150000,
        created_at=NOW,
        updated_at=NOW,
    )
    step1 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=1, status="pending",
    )
    step2 = ApprovalStep(
        id=uuid.uuid4(), approval_request_id=req.id,
        level=2, status="pending",
    )
    req.steps = [step1, step2]

    _setup_mock_db_for_workflow(mock_db, req, accountant)
    mock_db.delete = AsyncMock()
    set_policy(mock_db, approvers=0)

    result = await ApprovalService.approve_step(mock_db, req.id, accountant.id)

    assert result.status == "approved"
    assert result.total_levels == 1
    assert result.solo_approver is True
    mock_db.delete.assert_awaited_once_with(step2)


@pytest.mark.asyncio
async def test_reject_step_allows_an_owner_at_level_one(
    mock_db: AsyncMock,
    owner: User,
) -> None:
    """Refusing must be at least as easy as approving.

    `LEVEL_ROLES[1]` is (bookkeeper, accountant); an owner used to be refused
    for not being *literally* one of those, which locked the most senior user
    out of the only way to stop a request.
    """
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=1,
        requested_by=uuid.uuid4(),
        threshold_amount=150000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(), approval_request_id=req.id,
            level=1, status="pending",
        )
    ]

    _setup_mock_db_for_workflow(mock_db, req, owner)

    result = await ApprovalService.reject_step(mock_db, req.id, owner.id, "no")

    assert result.status == "rejected"


@pytest.mark.asyncio
async def test_reject_step_allows_the_requester_to_withdraw(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """You can always withdraw a request you raised yourself."""
    req = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        current_level=1,
        total_levels=2,
        requested_by=bookkeeper.id,
        threshold_amount=150000,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(), approval_request_id=req.id,
            level=1, status="pending",
        )
    ]

    _setup_mock_db_for_workflow(mock_db, req, bookkeeper)

    result = await ApprovalService.reject_step(mock_db, req.id, bookkeeper.id)

    assert result.status == "rejected"


# ---------------------------------------------------------------------------
# T3/T6 — an approval belongs to an entity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_request_stamps_the_transactions_entity(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """The request carries the entity of the transaction it approves.

    Regression: ApprovalRequest is EntityScoped but was created with
    entity_id NULL. The tenancy loader filters reads by the bound entity, so
    auto_approve could not reload the request it had just committed and
    raised ApprovalNotFound on every post at or above £500.
    """
    entity_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    settings = ApprovalSettings(
        id=1,
        dual_approval_enabled=True,
        dual_approval_threshold_pence=50000,
    )

    def _get(model, ident=None, *args, **kwargs):
        name = getattr(model, "__name__", "")
        if name == "Transaction":
            return SimpleNamespace(id=ident, entity_id=entity_id)
        if name == "User":
            return SimpleNamespace(id=ident, role="bookkeeper", is_active=True)
        return settings

    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.scalar = AsyncMock(return_value=2)
    mock_db.execute = AsyncMock()

    async def _refresh(obj, **kwargs):
        if isinstance(obj, ApprovalRequest):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
            obj.updated_at = NOW
            obj.steps = []

    mock_db.refresh = _refresh

    data = ApprovalCreate(
        transaction_id=transaction_id, threshold_amount=100000
    )
    await ApprovalService.create_request(mock_db, data, bookkeeper.id)

    created = next(
        call.args[0]
        for call in mock_db.add.call_args_list
        if isinstance(call.args[0], ApprovalRequest)
    )
    assert created.entity_id == entity_id


@pytest.mark.asyncio
async def test_create_request_falls_back_to_the_bound_entity_scope(
    mock_db: AsyncMock,
    bookkeeper: User,
) -> None:
    """No source row with an entity: the request's own bound scope stamps it."""
    entity_id = uuid.uuid4()
    settings = ApprovalSettings(
        id=1,
        dual_approval_enabled=True,
        dual_approval_threshold_pence=50000,
    )

    def _get(model, ident=None, *args, **kwargs):
        name = getattr(model, "__name__", "")
        if name == "User":
            return SimpleNamespace(id=ident, role="bookkeeper", is_active=True)
        return settings

    mock_db.get = AsyncMock(side_effect=_get)
    mock_db.scalar = AsyncMock(return_value=2)
    mock_db.execute = AsyncMock()

    async def _refresh(obj, **kwargs):
        if isinstance(obj, ApprovalRequest):
            obj.id = uuid.uuid4()
            obj.created_at = NOW
            obj.updated_at = NOW
            obj.steps = []

    mock_db.refresh = _refresh

    data = ApprovalCreate(
        transaction_id=uuid.uuid4(), threshold_amount=100000
    )
    with entity_scope(entity_id):
        await ApprovalService.create_request(mock_db, data, bookkeeper.id)

    created = next(
        call.args[0]
        for call in mock_db.add.call_args_list
        if isinstance(call.args[0], ApprovalRequest)
    )
    assert created.entity_id == entity_id
