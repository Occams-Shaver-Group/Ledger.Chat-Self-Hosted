"""Round-4 finding 34 — a scheduled report belongs to one company's book.

``list_schedules``/``get_schedule``/``delete_schedule`` used to return every
scheduled delivery in the deployment, including the personal address each one
mails P&L and balance-sheet data to.  These tests drive the real service with
a small session double: the scope comparison and the generated WHERE clause
are what is asserted, not a mock of the guard.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.models.report import ScheduledReport
from src.services.report_service import ReportService
from src.validators.report import ScheduleReportCreate

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


class _Count:
    def scalar_one(self):
        return 0


class _Rows:
    def scalars(self):
        return self

    def all(self):
        return []


class _Session:
    def __init__(self, *, row=None) -> None:
        self.row = row
        self.statements = []
        self.added = []
        self.commits = 0

    async def execute(self, statement):
        self.statements.append(str(statement))
        return _Count() if "count(" in str(statement) else _Rows()

    async def get(self, model, pk, **kwargs):
        if model is ScheduledReport:
            return self.row
        return SimpleNamespace(id=pk)

    def add(self, row) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, row) -> None:
        # The server defaults a real INSERT would fill in.
        row.id = row.id or uuid.uuid4()
        row.is_active = True
        row.run_count = 0
        row.created_at = NOW

    async def delete(self, row) -> None:
        return None


def _schedule(entity_id):
    return ScheduledReport(
        id=uuid.uuid4(),
        template_id=uuid.uuid4(),
        schedule="monthly",
        next_run=NOW,
        recipient_email="owner@example.com",
        format="json",
        entity_id=entity_id,
        created_at=NOW,
    )


@pytest.mark.asyncio
async def test_list_schedules_filters_to_the_resolved_company() -> None:
    db = _Session()

    items, total = await ReportService.list_schedules(
        db, entity_id=ENTITY_A
    )

    assert (items, total) == ([], 0)
    sql = " ".join(db.statements)
    assert "scheduled_reports.entity_id = " in sql
    assert "IS NULL" not in sql


@pytest.mark.asyncio
async def test_an_unscoped_list_is_the_legacy_null_book_not_every_company() -> None:
    db = _Session()

    await ReportService.list_schedules(db, entity_id=None)

    assert "scheduled_reports.entity_id IS NULL" in " ".join(db.statements)


@pytest.mark.asyncio
async def test_another_companys_schedule_is_reported_as_missing() -> None:
    db = _Session(row=_schedule(ENTITY_B))

    assert (
        await ReportService.get_schedule(
            db, db.row.id, entity_id=ENTITY_A
        )
        is None
    )
    assert (
        await ReportService.delete_schedule(
            db, db.row.id, entity_id=ENTITY_A
        )
        is False
    )


@pytest.mark.asyncio
async def test_create_schedule_persists_the_resolved_company() -> None:
    db = _Session()
    data = ScheduleReportCreate(
        template_id=uuid.uuid4(),
        schedule="monthly",
        next_run=NOW,
        recipient_email=None,
    )

    await ReportService.create_schedule(db, data, entity_id=ENTITY_A)

    assert db.added and db.added[0].entity_id == ENTITY_A
    assert db.commits == 1
