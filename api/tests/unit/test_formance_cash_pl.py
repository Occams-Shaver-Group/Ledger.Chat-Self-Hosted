"""F64-1 — the Formance P&L route serves a cash entity the settlement view.

The Formance engine reads accrual postings only, so a cash entity used to get a
409 mapped from the Postgres refusal. The route now returns the Postgres cash
P&L with ``cross_check.ok is None`` and the reason stated: one computation, no
invented second opinion.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.validators.report import (
    CashBasisAmounts,
    CashBasisDisclosure,
    PnLSection,
    ProfitAndLossReport,
)

ENTITY_ID = uuid.uuid4()


def _report(basis: str) -> ProfitAndLossReport:
    section = PnLSection(section_name="Revenue", accounts=[], subtotal=0)
    empty = PnLSection(section_name="Expenses", accounts=[], subtotal=0)
    disclosure = CashBasisDisclosure(
        complete=True,
        accrual=CashBasisAmounts(),
        cash=CashBasisAmounts(),
        adjustment=CashBasisAmounts(),
        unapplied_receipts=CashBasisAmounts(),
        unapplied_payments=CashBasisAmounts(),
        declared_paid=CashBasisAmounts(),
    )
    return ProfitAndLossReport(
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        revenue=section,
        direct_costs=PnLSection(section_name="Direct Costs", accounts=[], subtotal=0),
        gross_profit=0,
        expenses=empty,
        net_profit=0,
        basis=basis,
        cash_basis=disclosure if basis == "cash" else None,
        framework="uk-gaap",
        generated_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
    )


def _entity(basis: str) -> SimpleNamespace:
    return SimpleNamespace(id=ENTITY_ID, accounting_basis=basis, currency="GBP")


def _client(basis: str) -> TestClient:
    entity = _entity(basis)

    class _Db:
        async def get(self, model, pk):
            return entity

    app.dependency_overrides[get_db] = lambda: _Db()
    return TestClient(app)


def test_a_cash_entitys_formance_pl_is_the_settlement_view() -> None:
    with (
        patch(
            "src.routes.formance_reports._resolve_scope",
            new_callable=AsyncMock,
            return_value=(ENTITY_ID, "entity-abc123"),
        ),
        patch(
            "src.routes.formance_reports.discover_assets",
            new_callable=AsyncMock,
            return_value=["GBP/2"],
        ),
        patch(
            "src.services.report_service.ReportService.run_pl",
            new_callable=AsyncMock,
            return_value=_report("cash"),
        ) as run_pl,
    ):
        response = _client("cash").get(
            "/api/v1/reports/formance/pl",
            params={"period_start": "2026-01-01", "period_end": "2026-12-31"},
        )

    app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    body = response.json()
    assert body["report"]["basis"] == "cash"
    assert body["report"]["cash_basis"]["method"] == "settlement"
    assert body["cross_check"]["ok"] is None
    assert "accrual-only" in body["cross_check"]["note"]
    run_pl.assert_awaited_once()


def test_an_accrual_entity_still_goes_through_the_engine() -> None:

    with (
        patch(
            "src.routes.formance_reports._resolve_scope",
            new_callable=AsyncMock,
            return_value=(ENTITY_ID, "entity-abc123"),
        ),
        patch(
            "src.routes.formance_reports.discover_assets",
            new_callable=AsyncMock,
            return_value=["GBP/2"],
        ),
        patch(
            "src.routes.formance_reports.generate_pl",
            new_callable=AsyncMock,
            return_value={
                "identity_ok": True,
                "revenue": {"total": 0},
                "direct_costs": {"total": 0},
                "expenses": {"total": 0},
            },
        ) as generate,
        patch(
            "src.routes.formance_reports.verify_against_postgres",
            new_callable=AsyncMock,
            return_value=[],
        ),
    ):
        response = _client("accrual").get(
            "/api/v1/reports/formance/pl",
            params={"period_start": "2026-01-01", "period_end": "2026-12-31"},
        )

    app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    assert response.json()["cross_check"]["ok"] is True
    generate.assert_awaited_once()
