"""Unit tests for PeriodLockService — the year-end period lock reader."""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.year_end import FiscalYearClose, PeriodLock
from src.services.period_lock_service import PeriodClosedError, PeriodLockService


def _lock(locked_through: date | None) -> MagicMock:
    lock = MagicMock(spec=PeriodLock)
    lock.locked_through = locked_through
    return lock


def _close(
    *,
    entity_id: uuid.UUID,
    transaction_id: uuid.UUID,
    status: str = "closing",
    fiscal_year_end: date = date(2026, 3, 31),
    closing_journal_id: uuid.UUID | None = ...,
) -> MagicMock:
    close = MagicMock(spec=FiscalYearClose)
    close.id = uuid.uuid4()
    close.entity_id = entity_id
    close.status = status
    close.fiscal_year_end = fiscal_year_end
    close.closing_journal_id = (
        transaction_id if closing_journal_id is ... else closing_journal_id
    )
    return close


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


# ---------------------------------------------------------------------------
# Close-row authorisation helpers
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_is_close_posting_authorised_valid_closing_close() -> None:
    entity_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    close = _close(entity_id=entity_id, transaction_id=transaction_id)
    db = AsyncMock()
    db.get = AsyncMock(return_value=close)

    assert await PeriodLockService.is_close_posting_authorised(
        db,
        entity_id=entity_id,
        transaction_id=transaction_id,
        effective_date=date(2026, 3, 31),
        close_id=close.id,
    ) is True
    db.get.assert_awaited_once_with(FiscalYearClose, close.id)


@pytest.mark.asyncio
async def test_is_close_posting_authorised_rejects_close_id_none() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=_close(
        entity_id=uuid.uuid4(), transaction_id=uuid.uuid4()
    ))

    assert await PeriodLockService.is_close_posting_authorised(
        db,
        entity_id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        effective_date=date(2026, 3, 31),
        close_id=None,
    ) is False
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_is_close_posting_authorised_missing_close_row() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    assert await PeriodLockService.is_close_posting_authorised(
        db,
        entity_id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        effective_date=date(2026, 3, 31),
        close_id=uuid.uuid4(),
    ) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, value",
    [
        ("entity_id", uuid.uuid4()),
        ("status", "closed"),
        ("status", "open"),
        ("status", "review"),
        ("status", "reopened"),
        ("fiscal_year_end", date(2026, 4, 1)),
        ("closing_journal_id", uuid.uuid4()),
        ("closing_journal_id", None),
    ],
)
async def test_is_close_posting_authorised_rejects_mismatches(
    field: str, value
) -> None:
    entity_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    close = _close(entity_id=entity_id, transaction_id=transaction_id)
    setattr(close, field, value)
    db = AsyncMock()
    db.get = AsyncMock(return_value=close)

    assert await PeriodLockService.is_close_posting_authorised(
        db,
        entity_id=entity_id,
        transaction_id=transaction_id,
        effective_date=date(2026, 3, 31),
        close_id=close.id,
    ) is False


@pytest.mark.asyncio
async def test_is_close_reversal_authorised_valid_closed_close() -> None:
    entity_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    close = _close(
        entity_id=entity_id,
        transaction_id=transaction_id,
        status="closed",
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=close)

    assert await PeriodLockService.is_close_reversal_authorised(
        db,
        entity_id=entity_id,
        transaction_id=transaction_id,
        effective_date=date(2026, 3, 31),
        close_id=close.id,
    ) is True
    db.get.assert_awaited_once_with(FiscalYearClose, close.id)


@pytest.mark.asyncio
async def test_is_close_reversal_authorised_rejects_close_id_none() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=_close(
        entity_id=uuid.uuid4(), transaction_id=uuid.uuid4(), status="closed"
    ))

    assert await PeriodLockService.is_close_reversal_authorised(
        db,
        entity_id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        effective_date=date(2026, 3, 31),
        close_id=None,
    ) is False
    db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_is_close_reversal_authorised_missing_close_row() -> None:
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    assert await PeriodLockService.is_close_reversal_authorised(
        db,
        entity_id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        effective_date=date(2026, 3, 31),
        close_id=uuid.uuid4(),
    ) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, value",
    [
        ("entity_id", uuid.uuid4()),
        ("status", "closing"),
        ("status", "reopened"),
        ("status", "open"),
        ("fiscal_year_end", date(2026, 4, 1)),
        ("closing_journal_id", uuid.uuid4()),
        ("closing_journal_id", None),
    ],
)
async def test_is_close_reversal_authorised_rejects_mismatches(
    field: str, value
) -> None:
    entity_id = uuid.uuid4()
    transaction_id = uuid.uuid4()
    close = _close(
        entity_id=entity_id,
        transaction_id=transaction_id,
        status="closed",
    )
    setattr(close, field, value)
    db = AsyncMock()
    db.get = AsyncMock(return_value=close)

    assert await PeriodLockService.is_close_reversal_authorised(
        db,
        entity_id=entity_id,
        transaction_id=transaction_id,
        effective_date=date(2026, 3, 31),
        close_id=close.id,
    ) is False
