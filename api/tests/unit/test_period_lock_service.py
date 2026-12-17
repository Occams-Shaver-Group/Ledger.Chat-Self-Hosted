"""Unit tests for PeriodLockService — the year-end period lock reader."""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.year_end import PeriodLock
from src.services.period_lock_service import PeriodClosedError, PeriodLockService


def _lock(locked_through: date | None) -> MagicMock:
    lock = MagicMock(spec=PeriodLock)
    lock.locked_through = locked_through
    return lock


@pytest.mark.asyncio
async def test_get_lock_uses_db_get_with_period_lock_and_entity_id() -> None:
    entity_id = uuid.uuid4()
    lock = _lock(date(2026, 3, 31))
    db = AsyncMock()
    db.get = AsyncMock(return_value=lock)

    assert await PeriodLockService.get_lock(db, entity_id) is lock
    db.get.assert_awaited_once_with(PeriodLock, entity_id)


@pytest.mark.asyncio
async def test_get_lock_missing_returns_none() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    assert await PeriodLockService.get_lock(db, uuid.uuid4()) is None


@pytest.mark.asyncio
async def test_assert_open_no_lock_row_allows() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    assert (
        await PeriodLockService.assert_open(db, uuid.uuid4(), date(2025, 1, 1))
        is None
    )


@pytest.mark.asyncio
async def test_assert_open_unlocked_row_allows() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=_lock(None))
    assert (
        await PeriodLockService.assert_open(db, uuid.uuid4(), date(2025, 1, 1))
        is None
    )


@pytest.mark.asyncio
async def test_assert_open_later_date_allowed() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=_lock(date(2025, 12, 31)))
    assert (
        await PeriodLockService.assert_open(db, uuid.uuid4(), date(2026, 1, 1))
        is None
    )


@pytest.mark.asyncio
async def test_assert_open_date_equal_locked_through_refused() -> None:
    locked = date(2025, 12, 31)
    db = AsyncMock()
    db.get = AsyncMock(return_value=_lock(locked))

    with pytest.raises(PeriodClosedError) as excinfo:
        await PeriodLockService.assert_open(db, uuid.uuid4(), locked)
    assert excinfo.value.locked_through == locked


@pytest.mark.asyncio
async def test_assert_open_earlier_date_refused() -> None:
    locked = date(2025, 12, 31)
    db = AsyncMock()
    db.get = AsyncMock(return_value=_lock(locked))

    with pytest.raises(PeriodClosedError) as excinfo:
        await PeriodLockService.assert_open(db, uuid.uuid4(), date(2025, 6, 1))
    assert excinfo.value.locked_through == locked


def test_period_closed_error_contract() -> None:
    locked = date(2025, 12, 31)
    err = PeriodClosedError(locked)
    assert err.status_code == 409
    assert err.error_type == "period_closed"
    assert err.locked_through == locked
    assert "2025-12-31" in err.message
    assert "closed" in err.message.lower()
    assert "reopen" in err.message.lower()
    assert "correction" in err.message.lower()
    assert str(err) == err.message
