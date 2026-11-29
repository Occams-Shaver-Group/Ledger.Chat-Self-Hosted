"""F63-6 H3 — the scheduler gives the report an entity.

``ScheduledReport`` has no entity column, so ``_build_report`` resolved the
single active entity only for the currency. On a single-cash-entity
deployment the tick emailed an UNSCOPED ACCRUAL P&L and recorded it
"generated". The same resolution now scopes the run, so the entity's basis
gate (refusal) and framework (wording) apply; none/ambiguous keeps the
legacy unscoped behaviour.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.scheduler.service import SchedulerService
from src.validators.report import ReportRunRequest

MOMENT = datetime(2026, 11, 29, 3, 0, 0, tzinfo=timezone.utc)


def _entity(basis: str = "accrual", framework: str = "uk-gaap") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Cash Retail Ltd" if basis == "cash" else "Accrual Trading Ltd",
        is_active=True,
        framework=framework,
        accounting_basis=basis,
        fiscal_year_start="04-06",
        jurisdiction="GB",
        tax_system="vat",
        currency="GBP",
    )


class _FakeDb:
    """Entities for the active-entity select, no rows for the ledger."""

    def __init__(self, entities: list[SimpleNamespace]) -> None:
        self.entities = entities
        self.entity_by_id = {e.id: e for e in entities}
        self.schedule = None
        self.commit = AsyncMock()

    async def execute(self, stmt):
        sql = str(stmt).lower()
        rows = self.entities if "from entities" in sql else []
        result = MagicMock()
        result.scalars.return_value.all.return_value = rows
        result.scalars.return_value.first.return_value = None
        result.scalar_one_or_none.return_value = None
        return result

    async def get(self, model, pk):
        name = getattr(model, "__name__", "")
        if name == "ReportTemplate":
            return SimpleNamespace(
                id=pk, name="profit_and_loss", display_name="Profit & Loss"
            )
        if name == "ScheduledReport":
            return self.schedule
        return self.entity_by_id.get(pk)


def _schedule() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        template_id=uuid.uuid4(),
        schedule="monthly",
        format="json",
        recipient_email=None,
        is_active=True,
        next_run=MOMENT,
        last_run=None,
        last_status=None,
        last_error=None,
        run_count=0,
    )


def _request() -> ReportRunRequest:
    return ReportRunRequest(
        template_name="profit_and_loss",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31),
        format="json",
    )


@pytest.mark.asyncio
async def test_a_single_cash_entity_runs_as_the_settlement_view() -> None:
    """F64-1: the scheduled cash P&L now succeeds — as the cash settlement view.

    F63-6 made it fail visibly rather than email an unscoped accrual report;
    now the scoped run answers with the cash basis and its bridge.
    """
    entity = _entity(basis="cash")
    db = _FakeDb([entity])
    schedule = _schedule()
    db.schedule = schedule

    result = await SchedulerService.run_schedule(db, schedule, now=MOMENT)

    assert result["status"] == "generated", result
    assert schedule.last_status == "generated"
    assert schedule.last_error in (None, "")

    payload, _ = await SchedulerService._build_report(db, _request())
    assert payload["report"]["basis"] == "cash"
    assert payload["report"]["cash_basis"]["method"] == "settlement"
    assert payload["report"]["cash_basis"]["accrual"]["revenue"] == 0


@pytest.mark.asyncio
async def test_a_single_accrual_entity_runs_as_that_entity() -> None:
    entity = _entity(basis="accrual", framework="us-gaap")
    db = _FakeDb([entity])

    payload, _ = await SchedulerService._build_report(db, _request())

    assert payload["report"]["framework"] == "us-gaap"
    assert payload["report"]["basis"] == "accrual"
    assert payload["report"]["revenue"]["section_name"] == "Revenue"


@pytest.mark.asyncio
async def test_an_ambiguous_deployment_keeps_the_unscoped_report() -> None:
    db = _FakeDb([_entity(), _entity()])

    payload, _ = await SchedulerService._build_report(db, _request())

    # Two active entities: no scope can be guessed, so the legacy book.
    assert payload["report"]["framework"] == "uk-gaap"
    assert payload["currency"] == "GBP"
