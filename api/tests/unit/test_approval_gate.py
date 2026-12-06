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

    settings = ApprovalSettings(
        id=1,
        dual_approval_enabled=dual,
        dual_approval_threshold_pence=50000,
    )
    def _get(model, ident=None, *args, **kwargs):
        if getattr(model, "__name__", "") == "User":
            return MagicMock(id=ident, role="owner", is_active=True)
        return settings

    db.get = AsyncMock(side_effect=_get)
    db.scalar = AsyncMock(return_value=approvers)

    added: list[object] = []
    db.add = MagicMock(side_effect=added.append)

    def _result_for(stmt=None, *args, **kwargs):
        """execute() answers with the request this run just created.

        ``auto_approve`` re-reads the request it is deciding, so a double that
        always returns the pre-existing row would hand it a Mock.
        """
        m = MagicMock()

        def _one_or_none():
            for obj in added:
                if isinstance(obj, ApprovalRequest):
                    # A loaded relationship, as the real selectinload gives.
                    obj.steps = [
                        st for st in added
                        if isinstance(st, ApprovalStep)
                        and st.approval_request_id == obj.id
                    ]
                    return obj
            return existing

        m.scalar_one_or_none = _one_or_none
        m.scalars.return_value.first.return_value = existing
        return m

    db.execute = AsyncMock(side_effect=_result_for)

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
async def test_a_solo_account_records_its_own_decision_instead_of_blocking() -> None:
    """One user, one possible decision — so make it, and say what it was.

    The live defect this replaces: a solo account above £500 was handed a
    request nobody could ever approve (the only possible approver is the
    requester), so the entry could never post and the user was told a second
    approver was needed on a single-user book.
    """
    requester = uuid.uuid4()
    db = _session()
    await _enforce_approval(db, _draft(50_000), requester)

    requests = [o for o in db.added if isinstance(o, ApprovalRequest)]
    steps = [o for o in db.added if isinstance(o, ApprovalStep)]

    assert len(requests) == 1
    # The regression: a request with no steps cannot be approved by anyone.
    assert len(steps) == 1
    assert steps[0].level == 1
    assert steps[0].approval_request_id == requests[0].id
    assert requests[0].total_levels == 1
    assert requests[0].approval_mode == "single"
    # ... and it is decided, honestly.
    assert requests[0].solo_approver is True
    assert requests[0].status == "approved"
    assert steps[0].status == "approved"
    assert steps[0].approver_id == requester
    assert "Self-authorised" in (steps[0].comment or "")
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
    db = _session(existing=MagicMock(status="approved", threshold_amount=500_000))
    await _enforce_approval(db, _draft(500_000), uuid.uuid4())
    db.add.assert_not_called()


# ---------------------------------------------------------------------------
# SEC-F1 (2026-12-04) — the gate must check that the approval COVERS the
# amount being posted. Before this, any row with status="approved" released
# any amount, and the row's threshold_amount was whatever the caller sent.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_approval_for_a_smaller_amount_cannot_release_a_large_post() -> None:
    """A £500 approval must not release a £50,000 draft."""
    # A book with a second approver, so create_request cannot self-authorise.
    db = _session(
        existing=MagicMock(status="approved", threshold_amount=50_000),
        approvers=2,
        dual=True,
    )
    with pytest.raises(ApprovalRequiredError):
        await _enforce_approval(db, _draft(5_000_000), uuid.uuid4())


@pytest.mark.asyncio
async def test_an_approval_covering_the_amount_still_lets_the_post_through() -> None:
    """The coverage rule must not break the legitimate case."""
    db = _session(existing=MagicMock(status="approved", threshold_amount=500_000))
    await _enforce_approval(db, _draft(500_000), uuid.uuid4())
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_negative_draft_still_needs_approval() -> None:
    """A refund/reversal draft of -£50,000 is still a £50,000 movement."""
    db = _session(existing=None, approvers=2, dual=True)
    with pytest.raises(ApprovalRequiredError):
        await _enforce_approval(db, _draft(-5_000_000), uuid.uuid4())
