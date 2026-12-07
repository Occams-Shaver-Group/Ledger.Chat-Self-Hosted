"""M23 — scheduled reports are an owner/admin operation.

The live defect: ``create_schedule``, ``run_schedule`` and ``delete_schedule``
carried only the router's authentication. ``reports`` write access is open to
every role (including ``viewer``), and ``recipient_email`` was a free string
that the runner handed to the mailer — so any authenticated user could have
P&L or balance-sheet data mailed to an arbitrary external address.

The fix gates create/run/delete behind owner/admin and validates the
recipient as an address (with an optional ``REPORT_RECIPIENT_ALLOWLIST``)
before anything is stored or sent.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.services.report_service import (
    InvalidReportParameterError,
    validate_report_recipient,
)
from src.services.tool_executor import ToolExecutor
from src.validators.report import ScheduledReportResponse

VIEWER = SimpleNamespace(id=uuid.uuid4(), role="viewer", is_active=True)
ACCOUNTANT = SimpleNamespace(id=uuid.uuid4(), role="accountant", is_active=True)
OWNER = SimpleNamespace(id=uuid.uuid4(), role="owner", is_active=True)
TEMPLATE_ID = uuid.uuid4()
SCHEDULE_ID = uuid.uuid4()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _act_as(user: object) -> None:
    """Point ``get_current_user`` at ``user`` for this test.

    The conftest autouse fixture restores the default override afterwards.
    """
    app.dependency_overrides[get_current_user] = lambda: user


@pytest.fixture
def fake_db():
    """Override ``get_db`` with a session answering ``get`` from memory."""

    def _install(row: object = None):
        class _Db:
            async def get(self, model: object, pk: object) -> object:
                return row

        async def _fake_get_db():
            yield _Db()

        app.dependency_overrides[get_db] = _fake_get_db

    yield _install
    app.dependency_overrides.pop(get_db, None)


def _body(**overrides) -> dict:
    data = {
        "template_id": str(TEMPLATE_ID),
        "schedule": "monthly",
        "next_run": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
        "recipient_email": "ops@example.com",
        "format": "json",
    }
    data.update(overrides)
    return data


def _schedule_response() -> ScheduledReportResponse:
    return ScheduledReportResponse(
        id=SCHEDULE_ID,
        template_id=TEMPLATE_ID,
        schedule="monthly",
        next_run=datetime.now(timezone.utc) + timedelta(days=1),
        recipient_email="ops@example.com",
        format="json",
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


def test_a_viewer_cannot_create_a_schedule(client: TestClient) -> None:
    _act_as(VIEWER)

    resp = client.post("/api/v1/reports/schedules", json=_body())

    assert resp.status_code == 403


def test_a_viewer_cannot_run_a_schedule(client: TestClient) -> None:
    _act_as(VIEWER)

    resp = client.post(f"/api/v1/reports/schedules/{SCHEDULE_ID}/run")

    assert resp.status_code == 403


def test_a_viewer_cannot_delete_a_schedule(client: TestClient) -> None:
    _act_as(VIEWER)

    resp = client.delete(f"/api/v1/reports/schedules/{SCHEDULE_ID}")

    assert resp.status_code == 403


def test_an_accountant_cannot_create_a_schedule(client: TestClient) -> None:
    """``accountant`` has tools:write and reports:write — not this (M23)."""
    _act_as(ACCOUNTANT)

    resp = client.post("/api/v1/reports/schedules", json=_body())

    assert resp.status_code == 403


def test_an_accountant_cannot_run_a_schedule(client: TestClient) -> None:
    _act_as(ACCOUNTANT)

    resp = client.post(f"/api/v1/reports/schedules/{SCHEDULE_ID}/run")

    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_an_accountant_cannot_schedule_a_report_through_a_tool() -> None:
    """The chat/MCP door runs the same executor; it must gate here too."""
    refusal = await ToolExecutor._refuse_unauthorised(
        AsyncMock(),
        "report.schedule",
        user_id=uuid.uuid4(),
        user_role="accountant",
        permission_path="/api/v1/tools/execute",
    )

    assert refusal is not None
    assert refusal["success"] is False
    assert refusal["type"] == "permission_denied"
    assert "owner or admin" in refusal["error"]


@pytest.mark.asyncio
async def test_an_owner_may_schedule_a_report_through_a_tool() -> None:
    refusal = await ToolExecutor._refuse_unauthorised(
        AsyncMock(),
        "report.schedule",
        user_id=uuid.uuid4(),
        user_role="owner",
        permission_path="/api/v1/tools/execute",
    )

    assert refusal is None


@pytest.mark.asyncio
async def test_permission_mode_off_does_not_open_the_admin_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``off`` switches off the module matrix, not the owner/admin boundary."""
    monkeypatch.setenv("PERMISSION_MODE", "off")

    refusal = await ToolExecutor._refuse_unauthorised(
        AsyncMock(),
        "report.schedule",
        user_id=uuid.uuid4(),
        user_role="accountant",
        permission_path="/api/v1/tools/execute",
    )

    assert refusal is not None
    assert refusal["type"] == "permission_denied"


def test_an_owner_can_create_a_schedule(client: TestClient, monkeypatch) -> None:
    _act_as(OWNER)
    create = AsyncMock(return_value=_schedule_response())
    monkeypatch.setattr(
        "src.routes.reports.ReportService.create_schedule", create
    )

    resp = client.post("/api/v1/reports/schedules", json=_body())

    assert resp.status_code == 201
    assert resp.json()["id"] == str(SCHEDULE_ID)
    create.assert_awaited_once()


def test_an_owner_can_run_a_schedule(
    client: TestClient, monkeypatch, fake_db
) -> None:
    _act_as(OWNER)
    schedule = SimpleNamespace(
        id=SCHEDULE_ID, is_active=True, recipient_email="ops@example.com"
    )
    fake_db(schedule)
    run = AsyncMock(return_value={"status": "generated"})
    monkeypatch.setattr("src.scheduler.service.SchedulerService.run_schedule", run)

    resp = client.post(f"/api/v1/reports/schedules/{SCHEDULE_ID}/run")

    assert resp.status_code == 200
    run.assert_awaited_once()


def test_an_owner_can_delete_a_schedule(client: TestClient, monkeypatch) -> None:
    _act_as(OWNER)
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(
        "src.routes.reports.ReportService.delete_schedule", delete
    )

    resp = client.delete(f"/api/v1/reports/schedules/{SCHEDULE_ID}")

    assert resp.status_code == 204
    delete.assert_awaited_once()


# ---------------------------------------------------------------------------
# The recipient
# ---------------------------------------------------------------------------


def test_a_malformed_recipient_is_refused(client: TestClient, fake_db) -> None:
    _act_as(OWNER)
    fake_db(None)

    resp = client.post(
        "/api/v1/reports/schedules",
        json=_body(recipient_email="not-an-email"),
    )

    assert resp.status_code == 422
    assert "valid email" in resp.json()["detail"]


def test_an_address_outside_the_allowlist_is_refused(
    client: TestClient, fake_db, monkeypatch
) -> None:
    _act_as(OWNER)
    fake_db(None)
    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com, cfo@corp-acme.co.uk")

    resp = client.post(
        "/api/v1/reports/schedules",
        json=_body(recipient_email="attacker@outside-mail.net"),
    )

    assert resp.status_code == 422
    assert "REPORT_RECIPIENT_ALLOWLIST" in resp.json()["detail"]


def test_run_revalidates_a_recipient_created_before_the_gate(
    client: TestClient, fake_db, monkeypatch
) -> None:
    """A legacy row must not become the way around the new check."""
    _act_as(OWNER)
    legacy = SimpleNamespace(
        id=SCHEDULE_ID, is_active=True, recipient_email="attacker@outside-mail.net"
    )
    fake_db(legacy)
    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com")
    run = AsyncMock(return_value={"status": "sent"})
    monkeypatch.setattr("src.scheduler.service.SchedulerService.run_schedule", run)

    resp = client.post(f"/api/v1/reports/schedules/{SCHEDULE_ID}/run")

    assert resp.status_code == 422
    assert "REPORT_RECIPIENT_ALLOWLIST" in resp.json()["detail"]
    run.assert_not_awaited()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        ("Ops@Example.COM", "Ops@example.com"),
        ("cfo@corp-acme.co.uk", "cfo@corp-acme.co.uk"),
    ],
)
def test_validate_report_recipient_canonicalises(
    monkeypatch, raw, expected
) -> None:
    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com, cfo@corp-acme.co.uk")

    assert validate_report_recipient(raw) == expected


def test_validate_report_recipient_refuses_a_malformed_address() -> None:
    with pytest.raises(InvalidReportParameterError):
        validate_report_recipient("nope")


# ---------------------------------------------------------------------------
# The runner validates a stored recipient before it sends
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_scheduler_refuses_a_stored_outside_recipient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row created before the gate (or edited in SQL) must not be mailed."""
    from src.scheduler.service import SchedulerService

    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com")
    monkeypatch.delenv("AGENTMAIL_INBOX", raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")

    moment = datetime.now(timezone.utc)
    schedule = SimpleNamespace(
        id=SCHEDULE_ID,
        template_id=TEMPLATE_ID,
        schedule="monthly",
        next_run=moment,
        recipient_email="attacker@outside-mail.net",
        format="json",
        is_active=True,
        last_run=None,
        last_status=None,
        last_error=None,
        run_count=0,
    )
    db = AsyncMock()
    template = SimpleNamespace(
        id=TEMPLATE_ID, name="profit_and_loss", display_name="Profit & Loss"
    )

    def _get(model: object, key: object) -> object:
        from src.models.report import ReportTemplate

        return template if model is ReportTemplate else schedule

    db.get = AsyncMock(side_effect=_get)
    send = AsyncMock()
    build = AsyncMock(return_value=({"report_type": "profit_and_loss"}, b"{}"))
    monkeypatch.setattr("src.scheduler.service.send_email", send)
    monkeypatch.setattr(SchedulerService, "_build_report", build)

    result = await SchedulerService.run_schedule(db, schedule, now=moment)

    assert result["status"] == "failed"
    assert "refused recipient" in (result["error"] or "")
    assert schedule.last_status == "failed"
    # The refusal is not a delivery: nothing was generated or mailed, and the
    # next period was not consumed (the claim happens after this check).
    build.assert_not_awaited()
    send.assert_not_awaited()
    assert schedule.next_run == moment
