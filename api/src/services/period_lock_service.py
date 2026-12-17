"""Reader for the per-entity period lock (year-end close).

The lock is a single row per entity (``period_locks``) holding the latest
date through which posting is closed, inclusive. Posting paths call
:meth:`PeriodLockService.assert_open` before writing; no cache is kept so a
reopen takes effect on the very next transaction.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from src.models.year_end import PeriodLock


class PeriodClosedError(Exception):
    """Posting is refused because the effective date is in a closed year."""

    status_code = 409
    error_type = "period_closed"

    def __init__(self, locked_through: date) -> None:
        self.locked_through = locked_through
        self.message = (
            f"The year is closed through {locked_through.isoformat()}; "
            "reopen the year to post a correction"
        )
        super().__init__(self.message)


class PeriodLockService:
    """Stateless period-lock reader."""

    @staticmethod
    async def get_lock(
        db: AsyncSession, entity_id: uuid.UUID
    ) -> Optional[PeriodLock]:
        """Return the entity's lock row, or None when it has none."""
        return await db.get(PeriodLock, entity_id)

    @staticmethod
    async def assert_open(
        db: AsyncSession,
        entity_id: uuid.UUID,
        effective_date: date,
    ) -> None:
        """Raise :class:`PeriodClosedError` when ``effective_date`` is locked."""
        lock = await PeriodLockService.get_lock(db, entity_id)
        if (
            lock is not None
            and lock.locked_through is not None
            and effective_date <= lock.locked_through
        ):
            raise PeriodClosedError(lock.locked_through)
