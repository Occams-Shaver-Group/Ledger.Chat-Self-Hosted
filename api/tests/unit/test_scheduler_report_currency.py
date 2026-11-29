"""F2: a scheduled report email prints the book's currency, not always GBP.

``ScheduledReport`` carries no entity column, so ``_build_report`` used to read
only ``request.entity_id`` and every unscoped schedule printed pounds. It now
resolves the SINGLE active entity once (``get_active_entity``) when the request
is unscoped: one USD-only deployment reports in dollars; no entity, or several
(ambiguous), stays GBP exactly as before.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.scheduler.render import render_html, render_text
from src.scheduler.service import SchedulerService
from src.validators.report import ReportRunRequest

PL = {
    "report_type": "profit_and_loss",
    "report": {
        "start_date": "2026-10-01",
        "end_date": "2026-10-31",
        "revenue": {
            "accounts": [
                {"account_code": "4000", "account_name": "Sales", "amount": 1_200_00}
            ],
            "subtotal": 1_200_00,
        },
        "net_profit": 1_200_00,
    },
}


class _Result:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeDb:
    """get_active_entity's only read: SELECT ... WHERE is_active."""

    def __init__(self, entities) -> None:
        self.entities = entities
        self.execute_calls = 0

    async def execute(self, stmt):
        self.execute_calls += 1
        return _Result(self.entities)

    async def get(self, model, pk):  # pragma: no cover — must not be needed
        raise AssertionError("an unscoped report should not get() a single entity")


def _entity(currency: str):
    return SimpleNamespace(id=uuid.uuid4(), currency=currency, is_active=True)


def _request(**overrides) -> ReportRunRequest:
    values = dict(
        template_name="Profit and Loss",
        start_date=date(2026, 10, 1),
        end_date=date(2026, 10, 31),
        format="html",
    )
    values.update(overrides)
    return ReportRunRequest(**values)


async def _build(db: _FakeDb) -> dict:
    fake_run = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: dict(PL)))
    with patch("src.services.report_service.ReportService.run", new=fake_run):
        payload, _ = await SchedulerService._build_report(db, _request())
    return payload


@pytest.mark.asyncio
async def test_a_usd_only_deployment_reports_in_dollars() -> None:
    db = _FakeDb([_entity("USD")])
    payload = await _build(db)

    assert payload["currency"] == "USD"
    assert "$" in render_text(payload)
    assert "$" in render_html(payload)
    assert "£" not in render_text(payload)
    assert db.execute_calls == 1, "one lookup for the whole report, not per row"


@pytest.mark.asyncio
async def test_no_active_entity_keeps_the_legacy_pounds() -> None:
    db = _FakeDb([])
    payload = await _build(db)

    assert payload["currency"] == "GBP"
    # The legacy statement is unchanged: bare numbers in the text body, the
    # pound in the HTML headline/column header.
    assert "1,200.00" in render_text(payload)
    assert "$" not in render_text(payload)
    assert "£" in render_html(payload)
    assert "$" not in render_html(payload)


@pytest.mark.asyncio
async def test_an_ambiguous_deployment_falls_back_to_pounds() -> None:
    db = _FakeDb([_entity("USD"), _entity("EUR")])
    payload = await _build(db)

    assert payload["currency"] == "GBP"
    assert "£" in render_html(payload)
