"""Issue #22 — a ledger read failure must be a 503, never a 500.

The bug report attached:

    GET /api/reports/formance/pl?period_start=2026-01-01&period_end=2026-12-01
        → 500 — {"detail":"Internal Server Error"}

The route calls the F9 engine, which reads the Formance ledger.  A ledger
that is down, named wrongly (the legacy ``"main"`` ledger a multi-entity
deployment never creates) or answering with something that is not JSON makes
the engine raise.  The route mapped only :class:`ReportEngineError`, so every
one of those escaped as an unhandled exception — FastAPI's bare 500 with no
sentence a user could act on, and no ``type`` the UI could render.

A report that cannot be *read* is not an internal fault: it is a 503 with a
structured ``ledger_unavailable`` body, exactly like the chat proxy's
``upstream_unreachable``.  These tests fail (500) before the fix.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient

from src.index import app

PERIOD = {"period_start": "2026-01-01", "period_end": "2026-12-01"}

#: report_type -> the engine function the route dispatches to.
ENGINE_BY_REPORT = {
    "pl": "generate_pl",
    "cash-flow": "generate_cash_flow",
    "funds": "generate_funds",
    "balance-sheet": "generate_bs",
    "trial-balance": "generate_tb",
    "aged-receivables": "generate_ar_aging",
    "aged-payables": "generate_ap_aging",
}


@pytest.fixture
def client() -> TestClient:
    """500s are observable instead of re-raised into the test."""
    return TestClient(app, raise_server_exceptions=False)


def _engine_failing(exc: Exception, report_type: str):
    """Patch the engine function this report type calls."""

    async def _raise(*_args, **_kwargs):
        raise exc

    return patch(
        f"src.routes.formance_reports.{ENGINE_BY_REPORT[report_type]}",
        new=AsyncMock(side_effect=_raise),
    )


def _scope_patch():
    """Resolve the legacy ledger so the test is independent of the database."""
    return patch(
        "src.routes.formance_reports._resolve_scope",
        new=AsyncMock(return_value=(None, "main")),
    )


@pytest.mark.parametrize("report_type", sorted(ENGINE_BY_REPORT))
def test_unreachable_ledger_is_503_not_500(
    client: TestClient, report_type: str
) -> None:
    """The captured failure: the ledger cannot be read → 503, not 500."""
    with (
        _scope_patch(),
        _engine_failing(httpx.ConnectError("all connection attempts failed"), report_type),
    ):
        response = client.get(
            f"/api/v1/reports/formance/{report_type}", params=PERIOD
        )

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["type"] == "ledger_unavailable"
    assert "ledger could not be read" in body["message"]
    assert "ConnectError" in body["message"]


@pytest.mark.parametrize("report_type", sorted(ENGINE_BY_REPORT))
def test_unknown_ledger_404_is_503_not_500(
    client: TestClient, report_type: str
) -> None:
    """A ledger name the ledger server does not know is a read failure too."""
    request = httpx.Request("GET", "http://formance-ledger:3068/main/transactions")
    response = httpx.Response(404, request=request, text="ledger not found")
    exc = httpx.HTTPStatusError("404 Not Found", request=request, response=response)

    with _scope_patch(), _engine_failing(exc, report_type):
        result = client.get(
            f"/api/v1/reports/formance/{report_type}", params=PERIOD
        )

    assert result.status_code == 503, result.text
    assert result.json()["type"] == "ledger_unavailable"


def test_non_json_ledger_answer_is_503_not_500(client: TestClient) -> None:
    """A 200 that is not JSON (a proxy page, a truncated body) is a read failure."""
    exc = json.JSONDecodeError("Expecting value", "<html>not json</html>", 0)

    with _scope_patch(), _engine_failing(exc, "pl"):
        response = client.get("/api/v1/reports/formance/pl", params=PERIOD)

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["type"] == "ledger_unavailable"
    assert "JSONDecodeError" in body["message"]


def test_the_route_logs_the_failure_it_swallows(client: TestClient, caplog) -> None:
    """The 503 must not hide the cause from the operator's log."""
    import logging

    with (
        _scope_patch(),
        _engine_failing(httpx.ConnectError("all connection attempts failed"), "pl"),
        caplog.at_level(logging.WARNING, logger="src.routes.formance_reports"),
    ):
        client.get("/api/v1/reports/formance/pl", params=PERIOD)

    assert any(
        "ledger read failed" in record.message for record in caplog.records
    )
