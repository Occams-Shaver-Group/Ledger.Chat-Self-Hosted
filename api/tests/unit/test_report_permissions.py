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
from unittest.mock import AsyncMock, patch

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


@pytest.fixture(autouse=True)
def _legacy_scope():
    """Scope resolution has its own tests; these exercise the RBAC gate."""
    with patch(
        "src.routes.reports.ReportService.resolve_scope",
        new_callable=AsyncMock,
        return_value=None,
    ):
        yield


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
    monkeypatch.setenv("REPORT_RECIPIENT_ALLOWLIST", "example.com")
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


def test_no_allowlist_and_no_owner_refuses_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("REPORT_RECIPIENT_ALLOWLIST", raising=False)
    monkeypatch.delenv("API_AUTH_EMAIL", raising=False)
    monkeypatch.delenv("OWNER_EMAIL", raising=False)

    with pytest.raises(InvalidReportParameterError, match="not configured"):
        validate_report_recipient("ops@example.com")


def test_the_owner_address_is_the_default_allowlist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("REPORT_RECIPIENT_ALLOWLIST", raising=False)
    monkeypatch.setenv("API_AUTH_EMAIL", "owner@example.com")

    assert validate_report_recipient("owner@example.com") == "owner@example.com"
    with pytest.raises(InvalidReportParameterError, match="ALLOWLIST"):
        validate_report_recipient("attacker@outside-mail.net")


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


# ---------------------------------------------------------------------------
# Kolega RPT-1 — a report's entity is resolved and validated, never trusted
# ---------------------------------------------------------------------------
#
# The defect: ``POST /reports/run`` passed the body's ``entity_id`` straight
# to the service (validated only for existence), and an OMITTED id produced an
# UNSCOPED report that pooled every company's transactions. The service now
# resolves the caller's company once and dispatches with that value.

from sqlalchemy.dialects import postgresql  # noqa: E402

from src.models.approval import ApprovalRequest, ApprovalStep  # noqa: E402


class _Rows:
    """A tiny AsyncResult stand-in for the scope session double."""

    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _ScopeDb:
    """Answers the entity/approval queries the routes make.

    ``fail`` makes every statement raise — the "store cannot answer" case the
    resolution must fail closed on. The entity predicates are evaluated from
    the compiled statement, so a missing predicate means "return every row".
    """

    def __init__(self, *, entities=(), fail: bool = False, approval=None) -> None:
        self.entities = list(entities)
        self.fail = fail
        self.approval = approval

    async def execute(self, stmt, *args, **kwargs):
        if self.fail:
            raise RuntimeError("store unavailable")
        sql = str(stmt)
        if "FROM entities" in sql:
            rows = list(self.entities)
            if "entities.is_active IS true" in sql:
                rows = [e for e in rows if e.is_active]
            params = stmt.compile(dialect=postgresql.dialect()).params
            wanted = {
                value
                for value in params.values()
                if isinstance(value, uuid.UUID)
            }
            if "entities.id = " in sql and wanted:
                rows = [e for e in rows if e.id in wanted]
            if "SELECT entities.id" in sql and "entities.name" not in sql:
                return _Rows([e.id for e in rows])
            return _Rows(rows)
        if self.approval is not None and "FROM approval_requests" in sql:
            return _Rows([self.approval])
        return _Rows([])

    async def get(self, model, pk, **kwargs):
        if self.fail:
            raise RuntimeError("store unavailable")
        for entity in self.entities:
            if entity.id == pk:
                return entity
        return None


def _fake_entity(name: str, *, active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name,
        is_active=active,
        jurisdiction="GB",
        framework="uk-gaap",
        accounting_basis="accrual",
        fiscal_year_start="04-06",
        currency="GBP",
        ledger_name=f"entity-{name.lower()}",
    )


def _install_scope_db(db: _ScopeDb) -> None:
    async def _fake_get_db():
        yield db

    app.dependency_overrides[get_db] = _fake_get_db


def _clear_scope_db() -> None:
    app.dependency_overrides.pop(get_db, None)


def _run_body(**overrides) -> dict:
    body = {
        "template_name": "profit_and_loss",
        "start_date": "2026-04-06",
        "end_date": "2026-06-30",
        "format": "json",
        "comparison": False,
    }
    body.update(overrides)
    return body


def test_an_unscoped_report_resolves_the_single_active_entity(
    client: TestClient, monkeypatch
) -> None:
    """An omitted entity_id must not mean "every company's book"."""
    _act_as(OWNER)
    alpha = _fake_entity("Alpha")
    _install_scope_db(_ScopeDb(entities=[alpha]))
    run_pl = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: {}))
    monkeypatch.setattr(
        "src.services.report_service.ReportService.run_pl", run_pl
    )
    try:
        resp = client.post("/api/v1/reports/run", json=_run_body())
    finally:
        _clear_scope_db()

    assert resp.status_code == 200, resp.text
    assert run_pl.await_args.kwargs["entity_id"] == alpha.id


def test_a_report_for_an_inactive_entity_is_refused(
    client: TestClient, monkeypatch
) -> None:
    """The body names the entity; it must be active, not merely exist."""
    _act_as(OWNER)
    gone = _fake_entity("Gone", active=False)
    _install_scope_db(_ScopeDb(entities=[gone]))
    run_pl = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: {}))
    monkeypatch.setattr(
        "src.services.report_service.ReportService.run_pl", run_pl
    )
    try:
        resp = client.post(
            "/api/v1/reports/run", json=_run_body(entity_id=str(gone.id))
        )
    finally:
        _clear_scope_db()

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"]["type"] == "entity_not_found"
    run_pl.assert_not_awaited()


def test_a_report_whose_scope_cannot_be_resolved_is_a_503(
    client: TestClient, monkeypatch
) -> None:
    """`I could not check` is never an unscoped report."""
    _act_as(OWNER)
    _install_scope_db(_ScopeDb(fail=True))
    run_pl = AsyncMock(return_value=SimpleNamespace(model_dump=lambda: {}))
    monkeypatch.setattr(
        "src.services.report_service.ReportService.run_pl", run_pl
    )
    try:
        resp = client.post("/api/v1/reports/run", json=_run_body())
    finally:
        _clear_scope_db()

    assert resp.status_code == 503, resp.text
    run_pl.assert_not_awaited()


def test_a_formance_report_fails_closed_when_the_scope_errors(
    client: TestClient,
) -> None:
    """RPT-2: an unreadable store must not fall back to the 'main' ledger."""
    _install_scope_db(_ScopeDb(fail=True))
    try:
        resp = client.get(
            "/api/v1/reports/formance/balance-sheet"
            "?as_at=2026-06-30"
        )
    finally:
        _clear_scope_db()

    assert resp.status_code == 503, resp.text
    assert resp.json()["type"] == "entity_scope_unavailable"


# ---------------------------------------------------------------------------
# Kolega OUT-1 — the outbox is an operator surface
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "bookkeeper", "accountant"])
def test_the_outbox_is_not_readable_by_ordinary_users(
    client: TestClient, role: str
) -> None:
    _act_as(SimpleNamespace(id=uuid.uuid4(), role=role, is_active=True))

    resp = client.get("/api/v1/ledger-outbox")

    assert resp.status_code == 403


@pytest.mark.parametrize("role", ["viewer", "bookkeeper", "accountant"])
def test_the_outbox_replay_is_not_triggerable_by_ordinary_users(
    client: TestClient, role: str
) -> None:
    _act_as(SimpleNamespace(id=uuid.uuid4(), role=role, is_active=True))

    resp = client.post("/api/v1/ledger-outbox/replay")

    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Kolega APR-1/APR-3 — approval detail and unlinked minting
# ---------------------------------------------------------------------------


def _approval_request(
    requested_by: uuid.UUID,
    *,
    approver_id: uuid.UUID | None = None,
) -> ApprovalRequest:
    request = ApprovalRequest(
        id=uuid.uuid4(),
        status="pending",
        requested_by=requested_by,
        current_level=1,
        total_levels=1,
        threshold_amount=250_000,
        reason="test",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    step = ApprovalStep(
        id=uuid.uuid4(),
        approval_request_id=request.id,
        approver_id=approver_id,
        level=1,
        status="pending",
        comment=None,
        decided_at=None,
    )
    request.steps = [step]
    return request


def test_an_unrelated_viewer_cannot_read_an_approval(
    client: TestClient,
) -> None:
    """APR-1: the detail names an amount and a reason; it is not public."""
    _act_as(VIEWER)
    request = _approval_request(uuid.uuid4(), approver_id=uuid.uuid4())
    _install_scope_db(_ScopeDb(approval=request))
    try:
        resp = client.get(f"/api/v1/approvals/{request.id}")
    finally:
        _clear_scope_db()

    assert resp.status_code == 404


def test_the_requester_can_still_read_their_own_approval(
    client: TestClient,
) -> None:
    _act_as(VIEWER)
    request = _approval_request(VIEWER.id)
    _install_scope_db(_ScopeDb(approval=request))
    try:
        resp = client.get(f"/api/v1/approvals/{request.id}")
    finally:
        _clear_scope_db()

    assert resp.status_code == 200, resp.text


def test_an_unlinked_approval_cannot_be_minted_by_a_bookkeeper(
    client: TestClient, monkeypatch
) -> None:
    """APR-3: with no linked row the caller's amount is the whole policy."""
    bookkeeper = SimpleNamespace(
        id=uuid.uuid4(), role="bookkeeper", is_active=True
    )
    _act_as(bookkeeper)
    create = AsyncMock()
    monkeypatch.setattr(
        "src.routes.approvals.ApprovalService.create_request", create
    )

    resp = client.post(
        "/api/v1/approvals/",
        json={"threshold_amount": 9_000_000, "reason": "no linked row"},
    )

    assert resp.status_code == 403
    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_approval_decision_takes_a_row_lock() -> None:
    """APR-2: read-then-write under FOR UPDATE, not a check-then-act race."""
    from src.services.approval_service import (
        ApprovalService,
        RequestNotPendingError,
    )

    request = _approval_request(uuid.uuid4())
    request.status = "approved"  # the select runs, then the status refuses
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_Rows([request]))

    with pytest.raises(RequestNotPendingError):
        await ApprovalService.approve_step(db, request.id, uuid.uuid4())

    first_statement = db.execute.await_args_list[0].args[0]
    assert "FOR UPDATE" in str(first_statement)


# ---------------------------------------------------------------------------
# Kolega MIG-1 — a Mode A commit/rollback is an owner/admin operation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "accountant", "bookkeeper"])
def test_a_cutover_commit_is_refused_to_non_admins(
    client: TestClient, role: str
) -> None:
    _act_as(SimpleNamespace(id=uuid.uuid4(), role=role, is_active=True))

    resp = client.post(
        f"/api/v1/migration/batches/{uuid.uuid4()}/commit",
        json={},
    )

    assert resp.status_code == 403


@pytest.mark.parametrize("role", ["viewer", "accountant"])
def test_a_cutover_rollback_is_refused_to_non_admins(
    client: TestClient, role: str
) -> None:
    _act_as(SimpleNamespace(id=uuid.uuid4(), role=role, is_active=True))

    resp = client.post(
        f"/api/v1/migration/batches/{uuid.uuid4()}/rollback",
        json={"reason": "test"},
    )

    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# Kolega FX-1 — revaluations are scoped and role-gated
# ---------------------------------------------------------------------------


def test_a_viewer_cannot_post_a_revaluation(client: TestClient) -> None:
    _act_as(VIEWER)

    resp = client.post(
        "/api/v1/fx/revaluations",
        json={"period_end": "2026-03-31", "rates": {"EUR": "0.90"}},
    )

    assert resp.status_code == 403


def test_a_revaluation_for_an_inactive_entity_is_refused(
    client: TestClient, monkeypatch
) -> None:
    from src.services.fx_revaluation import FxRevaluationService

    _act_as(ACCOUNTANT)
    gone = _fake_entity("Gone", active=False)
    _install_scope_db(_ScopeDb(entities=[gone]))
    run = AsyncMock()
    monkeypatch.setattr(FxRevaluationService, "run", run)
    try:
        resp = client.post(
            "/api/v1/fx/revaluations",
            json={
                "period_end": "2026-03-31",
                "rates": {"EUR": "0.90"},
                "entity_id": str(gone.id),
            },
        )
    finally:
        _clear_scope_db()

    assert resp.status_code == 404, resp.text
    run.assert_not_awaited()


# ---------------------------------------------------------------------------
# Kolega BR-1 — a rule categorizes only its own company's transactions
# ---------------------------------------------------------------------------


def _rule(name: str, category: str, priority: int, entity_id):
    from src.models.bank_rule import BankRule

    return BankRule(
        id=uuid.uuid4(),
        entity_id=entity_id,
        name=name,
        condition_field="description",
        condition_operator="contains",
        condition_value="TESCO",
        action_type="set_category",
        action_value=category,
        priority=priority,
        is_active=True,
    )


class _RuleDb:
    """Applies the rule statement's entity predicate, like a real store.

    A double that ignored the predicate would make the cross-company leak
    untestable (it returned every rule before the fix).
    """

    def __init__(self, transaction, account, rules) -> None:
        self.transaction = transaction
        self.account = account
        self.rules = list(rules)
        self.commits = 0

    async def execute(self, stmt, *args, **kwargs):
        sql = str(stmt)
        if "FROM bank_transactions" in sql:
            return _Rows([self.transaction])
        if "FROM bank_rules" in sql:
            if "bank_rules.entity_id IS NULL" in sql:
                return _Rows([r for r in self.rules if r.entity_id is None])
            params = stmt.compile(dialect=postgresql.dialect()).params
            wanted = {
                value
                for value in params.values()
                if isinstance(value, uuid.UUID)
            }
            return _Rows(
                [r for r in self.rules if r.entity_id in wanted]
            )
        return _Rows([])

    async def get(self, model, pk, **kwargs):
        return self.account if pk == self.account.id else None

    async def commit(self):
        self.commits += 1

    async def refresh(self, obj, attribute_names=None):
        return None


@pytest.mark.asyncio
async def test_a_rule_does_not_apply_to_another_companys_transaction() -> None:
    """BR-1: company B's higher-priority TESCO rule must not apply to A's row."""
    from datetime import date

    from src.models.bank_account import BankAccount, BankTransaction
    from src.services.bank_rule_service import BankRuleService

    a, b = uuid.uuid4(), uuid.uuid4()
    account = BankAccount(
        id=uuid.uuid4(),
        entity_id=a,
        name="Alpha Bank",
        currency="GBP",
        opening_balance=0,
        current_balance=0,
        is_active=True,
    )
    transaction = BankTransaction(
        id=uuid.uuid4(),
        bank_account_id=account.id,
        description="TESCO STORE 1234",
        amount=-5000,
        status="imported",
        date=date(2026, 5, 1),
        created_at=datetime.now(timezone.utc),
    )
    transaction.bank_account = account
    foreign_rule = _rule("B TESCO", "BetaCategory", 1, b)
    own_rule = _rule("A TESCO", "AlphaCategory", 100, a)
    db = _RuleDb(transaction, account, [foreign_rule, own_rule])

    result = await BankRuleService.apply_rules(db, transaction.id)

    assert result is not None
    assert transaction.category == "AlphaCategory", (
        "company B's rule categorized company A's transaction"
    )
