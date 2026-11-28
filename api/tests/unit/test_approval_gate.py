"""The posting gate above the auto-approval threshold (review finding 19)."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.orchestrator import ApprovalRequiredError, _enforce_approval


def _draft(total: int):
    return MagicMock(id=uuid.uuid4(), total_amount=total)


def _result(value):
    m = MagicMock()
    m.scalars.return_value.first.return_value = value
    return m


@pytest.mark.asyncio
async def test_below_threshold_posts_without_an_approval() -> None:
    db = AsyncMock()
    await _enforce_approval(db, _draft(49_999), uuid.uuid4())
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_above_threshold_requires_approval_and_creates_the_request() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(None))
    with pytest.raises(ApprovalRequiredError) as excinfo:
        await _enforce_approval(db, _draft(50_000), uuid.uuid4())
    db.add.assert_called_once()
    db.commit.assert_awaited_once()
    assert excinfo.value.approval_id is not None


@pytest.mark.asyncio
async def test_an_approved_request_lets_the_post_through() -> None:
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_result(MagicMock(status="approved")))
    await _enforce_approval(db, _draft(500_000), uuid.uuid4())
    db.add.assert_not_called()
