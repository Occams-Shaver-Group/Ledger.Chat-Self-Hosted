"""The posting gate above the auto-approval threshold (review finding 19).

The live defect this file now guards: the gate built its approval request by
hand, with no `approval_steps` rows, so no approver could ever decide it. The
first test therefore asserts the *steps*, not just that a request appeared.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.approval import ApprovalRequest, ApprovalSettings, ApprovalStep
from src.services.orchestrator import ApprovalRequiredError, _enforce_approval

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


def _draft(total: int):
    return MagicMock(id=uuid.uuid4(), total_amount=total)


def _result(value):
    m = MagicMock()
    m.scalars.return_value.first.return_value = value
    return m


def _session(*, existing=None, approvers: int = 0, dual: bool = False):
    """A session that behaves enough like the real one for create_request."""
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(existing))

    settings = ApprovalSettings(
        id=1,
        dual_approval_enabled=dual,
        dual_approval_threshold_pence=50000,
    )
    db.get = AsyncMock(return_value=settings)
    db.scalar = AsyncMock(return_value=approvers)

    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)

    async def _flush() -> None:
        for obj in added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()

    async def _refresh(obj: object, **kwargs: object) -> None:
        if isinstance(obj, ApprovalRequest):
            obj.created_at = obj.created_at or NOW
            obj.updated_at = obj.updated_at or NOW
            steps = [
                s for s in added
                if isinstance(s, ApprovalStep) and s.approval_request_id == obj.id
            ]
            for step in steps:
                # In production the server default fills this at INSERT.
                if step.id is None:
                    step.id = uuid.uuid4()
            obj.steps = steps

    db.flush = AsyncMock(side_effect=_flush)
    db.refresh = _refresh
    db.added = added
    return db


@pytest.mark.asyncio
async def test_below_threshold_posts_without_an_approval() -> None:
    db = _session()
    await _enforce_approval(db, _draft(49_999), uuid.uuid4())
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_above_threshold_requires_approval_and_creates_the_request() -> None:
    db = _session()
    with pytest.raises(ApprovalRequiredError) as excinfo:
        await _enforce_approval(db, _draft(50_000), uuid.uuid4())

    requests = [o for o in db.added if isinstance(o, ApprovalRequest)]
    steps = [o for o in db.added if isinstance(o, ApprovalStep)]

    assert len(requests) == 1
    assert excinfo.value.approval_id == requests[0].id
    # The regression: a request with no steps cannot be approved by anyone.
    assert len(steps) == 1
    assert steps[0].level == 1
    assert steps[0].approval_request_id == requests[0].id
    # One user on the account: the request is decidable, and says how.
    assert requests[0].total_levels == 1
    assert requests[0].solo_approver is True
    assert requests[0].approval_mode == "single"
    db.commit.assert_awaited()


@pytest.mark.asyncio
async def test_dual_approval_and_three_users_require_two_levels() -> None:
    db = _session(approvers=2, dual=True)
    with pytest.raises(ApprovalRequiredError):
        await _enforce_approval(db, _draft(150_000), uuid.uuid4())

    requests = [o for o in db.added if isinstance(o, ApprovalRequest)]
    steps = [o for o in db.added if isinstance(o, ApprovalStep)]
    assert requests[0].total_levels == 2
    assert requests[0].solo_approver is False
    assert len(steps) == 2


@pytest.mark.asyncio
async def test_an_approved_request_lets_the_post_through() -> None:
    db = _session(existing=MagicMock(status="approved"))
    await _enforce_approval(db, _draft(500_000), uuid.uuid4())
    db.add.assert_not_called()
