"""F63-6 B — the basis is read, and a cash book is refused rather than faked.

An accrual entity's reports say ``accrual``; a cash entity's P&L, balance
sheet and aging reports are a 409 whose message names the entity and says the
trial balance remains; the trial balance still answers, labelled ``cash``. An
unscoped report behaves exactly as it always did and says ``accrual``.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.services.report_service import (
    CashBasisReportUnavailableError,
    ReportService,
)
from src.validators.report import ReportRunRequest

NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)


def _entity(basis: str, framework: str = "uk-gaap") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Acme Widgets Inc",
        is_active=True,
        framework=framework,
        accounting_basis=basis,
        fiscal_year_start="04-06",
        jurisdiction="US",
        tax_system="sales_tax",
        currency="GBP",
    )


def _db(entity: SimpleNamespace | None = None) -> AsyncMock:
    """A session that answers ``db.get`` with the entity and every query empty."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = []
    result.scalars.return_value.first.return_value = None
    result.all.return_value = []
    result.scalar_one_or_none.return_value = entity
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    if entity is not None:
        db.get = AsyncMock(return_value=entity)
    return db


def _request(template: str, entity_id) -> ReportRunRequest:
    return ReportRunRequest(
        template_name=template,
        start_date=date(2026, 4, 6),
        end_date=date(2026, 6, 30),
        entity_id=entity_id,
    )


# ---------------------------------------------------------------------------
# Accrual and unscoped reports state what they are
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_accrual_entitys_pl_says_accrual() -> None:
    entity = _entity("accrual", framework="ifrs")
    report = await ReportService.run_pl(
        _db(entity), _request("profit_and_loss", entity.id), entity_id=entity.id
    )

    assert report.basis == "accrual"
    assert report.framework == "ifrs"


@pytest.mark.asyncio
async def test_an_accrual_entitys_balance_sheet_says_accrual() -> None:
    entity = _entity("accrual")
    report = await ReportService.run_bs(
        _db(entity), _request("balance_sheet", entity.id), entity_id=entity.id
    )

    assert report.basis == "accrual"
    assert report.framework == "uk-gaap"


@pytest.mark.asyncio
async def test_an_unscoped_report_behaves_as_today_and_says_accrual() -> None:
    db = _db()
    report = await ReportService.run_pl(
        db, _request("profit_and_loss", None), entity_id=None
    )

    assert report.basis == "accrual"
    assert report.framework == "uk-gaap"
    tb = await ReportService.run_tb(
        db, _request("trial_balance", None), entity_id=None
    )
    assert tb.basis == "accrual"
    # No entity was named, so no resolution happened at all.
    db.get.assert_not_called()


# ---------------------------------------------------------------------------
# A cash entity: the P&L is answered on the settlement view; the balance sheet
# and the aging reports still refuse with 409
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cash_entitys_pl_is_the_settlement_view() -> None:
    entity = _entity("cash")
    report = await ReportService.run_pl(
        _db(entity), _request("profit_and_loss", entity.id), entity_id=entity.id
    )

    assert report.basis == "cash"
    disclosure = report.cash_basis
    assert disclosure is not None
    assert disclosure.method == "settlement"
    assert disclosure.label == "Cash basis — settlement view"
    # The bridge is complete even on an empty book.
    assert disclosure.accrual.revenue == 0
    assert disclosure.cash.revenue == 0
    assert disclosure.adjustment.revenue == 0
    assert disclosure.complete is True
    assert disclosure.limits


@pytest.mark.parametrize("template", ["balance_sheet", "aged_ar", "aged_ap"])
@pytest.mark.asyncio
async def test_a_cash_entity_is_refused_by_the_other_statements(template: str) -> None:
    entity = _entity("cash")
    db = _db(entity)

    with pytest.raises(CashBasisReportUnavailableError) as raised:
        await ReportService.run(db, _request(template, entity.id))

    exc = raised.value
    assert exc.status_code == 409
    assert exc.code == "cash_basis_reports_unavailable"
    # The message names the entity …
    assert "Acme Widgets Inc" in exc.message
    # … says the P&L IS available and where …
    assert "profit & loss IS available" in exc.message
    assert "settlement view" in exc.message
    # … and what the reader can still have.
    assert "trial balance remains available" in exc.message
    assert "basis-independent" in exc.message


@pytest.mark.parametrize("static_builder", ["run_bs", "run_ar_aging", "run_ap_aging"])
@pytest.mark.asyncio
async def test_each_remaining_statement_refuses_directly(static_builder: str) -> None:
    entity = _entity("cash")
    db = _db(entity)
    method = getattr(ReportService, static_builder)

    with pytest.raises(CashBasisReportUnavailableError):
        await method(db, _request("profit_and_loss", entity.id), entity_id=entity.id)


# ---------------------------------------------------------------------------
# The trial balance keeps working, and says which book it is
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cash_entitys_trial_balance_still_runs() -> None:
    entity = _entity("cash", framework="us-gaap")

    report = await ReportService.run_tb(
        _db(entity), _request("trial_balance", entity.id), entity_id=entity.id
    )

    assert report.basis == "cash"
    assert report.framework == "us-gaap"
    assert report.balanced is True


# ---------------------------------------------------------------------------
# On the wire: 200 for the P&L (with the bridge), 409 for the balance sheet,
# 200 for the trial balance
# ---------------------------------------------------------------------------


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _post(template: str):
    entity = _entity("cash")
    app.dependency_overrides[get_db] = lambda: _db(entity)
    try:
        async with _client() as client:
            return await client.post(
                "/api/v1/reports/run",
                json={
                    "template_name": template,
                    "start_date": "2026-04-06",
                    "end_date": "2026-06-30",
                    "entity_id": str(entity.id),
                },
            )
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_the_run_route_returns_the_cash_pl_as_200_with_the_bridge() -> None:
    response = await _post("profit_and_loss")

    assert response.status_code == 200
    report = response.json()["report"]
    assert report["basis"] == "cash"
    assert report["cash_basis"]["method"] == "settlement"
    assert report["cash_basis"]["accrual"]["revenue"] == 0


@pytest.mark.asyncio
async def test_the_run_route_sends_the_cash_refusal_as_409() -> None:
    response = await _post("balance_sheet")

    assert response.status_code == 409
    # F63-6 H4: the refusal keeps its machine-readable code at the boundary,
    # the way the Formance route already answers {"type", "message"}.
    detail = response.json()["detail"]
    assert detail["type"] == "cash_basis_reports_unavailable"
    assert "Acme Widgets Inc" in detail["message"]
    assert "trial balance remains available" in detail["message"]


@pytest.mark.asyncio
async def test_the_run_route_returns_the_cash_trial_balance_as_200() -> None:
    response = await _post("trial_balance")

    assert response.status_code == 200
    assert response.json()["report"]["basis"] == "cash"
