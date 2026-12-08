"""Round-5 security regressions for the approval / reports stream.

Finding map (Kolega round-5 scan):

* 54544a8c — approval request listing and the pending queue must be scoped to
  the caller's company. ``None`` is the legacy NULL book, never "every
  company"; a foreign request is hidden, not refused.
* 1ab2ddb9 — the aged-receivables invoice query must apply the report's
  resolved entity predicate (it used to read every company's invoices).
* 0c522ba1 — the Formance posted-transaction scope set must be entity
  filtered, or every company's postings reach the P&L/BS/cash-flow/funds.
* 6d36c1ba — the owner/admin ledger-outbox read must be scoped through the
  transaction each row mirrors (the outbox has no company column).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.models.approval import ApprovalRequest, ApprovalStep
from src.models.ledger_outbox import LedgerOutbox
from src.models.user import User
from src.routes._entity_scope import entity_scope
from src.services import formance_reports
from src.services.approval_service import ApprovalService
from src.services.report_service import ReportService
from src.validators.report import ReportRunRequest

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()


# ---------------------------------------------------------------------------
# Small doubles. They answer the session protocol and (for the scoping tests)
# apply the entity parameter the service put in its statement, so the
# assertions are on the service's own SQL decision rather than on a mock.
# ---------------------------------------------------------------------------


class _Rows:
    def __init__(self, rows=None, one=None) -> None:
        self._rows = [] if rows is None else list(rows)
        self._one = one

    def scalars(self):
        return self

    def all(self):
        return self._rows

    def scalar_one(self):
        return self._one

    def scalar_one_or_none(self):
        return self._one

    def first(self):
        return self._rows[0] if self._rows else None


def _wanted_entity(stmt):
    """The entity a statement was scoped to, read from its bound params.

    ``None`` means the statement used ``entity_id IS NULL`` (the legacy
    NULL book) or had no entity predicate at all.
    """
    values = [
        value
        for key, value in stmt.compile().params.items()
        if key.startswith("entity_id")
    ]
    return values[0] if values else None


def _request(
    *,
    linked_entity: uuid.UUID | None,
    status: str = "pending",
) -> ApprovalRequest:
    req = ApprovalRequest(
        id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        invoice_id=None,
        vat_return_id=None,
        status=status,
        requested_by=uuid.uuid4(),
        current_level=1,
        total_levels=1,
        reason="payment",
        threshold_amount=100_000,
        approval_mode="single",
        solo_approver=False,
        created_at=NOW,
        updated_at=NOW,
    )
    req.steps = [
        ApprovalStep(
            id=uuid.uuid4(),
            approval_request_id=req.id,
            level=1,
            status="pending",
            approver_id=None,
            comment=None,
            decided_at=None,
        )
    ]
    req._test_linked_entity = linked_entity
    return req


class _ApprovalDb:
    """A session double that evaluates the approval book predicate.

    Each request is keyed to the entity of the row it approves (``None`` for
    an unlinked or legacy request). The filter mirrors the SQL the service
    builds: same book → visible, other book → hidden.
    """

    def __init__(self, requests: list[ApprovalRequest], user: User | None = None):
        self.requests = requests
        self.user = user
        self.statements: list[object] = []

    def _matching(self, stmt) -> list[ApprovalRequest]:
        wanted = _wanted_entity(stmt)
        return [r for r in self.requests if r._test_linked_entity == wanted]

    async def execute(self, stmt):
        self.statements.append(stmt)
        sql = str(stmt)
        if "FROM users" in sql:
            return _Rows(one=self.user)
        matched = self._matching(stmt)
        if "count(*)" in sql:
            return _Rows(one=len(matched))
        return _Rows(rows=matched)

    async def commit(self) -> None:
        return None

    async def refresh(self, obj, **kwargs) -> None:
        return None


# ---------------------------------------------------------------------------
# 54544a8c — the book predicate itself
# ---------------------------------------------------------------------------


def test_a_company_scope_matches_only_rows_linked_to_that_company() -> None:
    sql = str(ApprovalService._book_scope(ENTITY_A))

    # All three link kinds are scoped: a request approved through the
    # transaction, invoice or VAT-return route must not slip out of the book.
    assert "transactions.entity_id = :entity_id_1" in sql
    assert "invoices.entity_id = :entity_id_2" in sql
    assert "vat_returns.entity_id = :entity_id_3" in sql
    # A scoped listing must never include an unscoped (unlinked) request.
    assert "approval_requests.transaction_id IS NULL" not in sql


def test_a_null_scope_is_the_legacy_null_book_never_every_company() -> None:
    sql = str(ApprovalService._book_scope(None))

    assert "transactions.entity_id IS NULL" in sql
    assert "invoices.entity_id IS NULL" in sql
    assert "vat_returns.entity_id IS NULL" in sql
    # Only the legacy book also owns a request that names no linked row.
    assert "approval_requests.transaction_id IS NULL" in sql
    assert ApprovalService._book_scope(None).compile().params == {}


# ---------------------------------------------------------------------------
# 54544a8c — list_requests / get_pending_approvals
# ---------------------------------------------------------------------------


async def test_list_requests_returns_only_the_callers_company() -> None:
    mine = _request(linked_entity=ENTITY_A)
    theirs = _request(linked_entity=ENTITY_B)
    unlinked = _request(linked_entity=None)
    db = _ApprovalDb([mine, theirs, unlinked])

    items, total = await ApprovalService.list_requests(
        db, entity_id=ENTITY_A
    )

    assert [item.id for item in items] == [mine.id]
    assert total == 1
    # The foreign id is absent — the listing hides it, it does not name it.
    assert theirs.id not in {item.id for item in items}
    assert "transactions.entity_id" in str(db.statements[0])


async def test_list_requests_legacy_scope_is_only_the_null_book() -> None:
    modern = _request(linked_entity=ENTITY_A)
    legacy = _request(linked_entity=None)
    db = _ApprovalDb([modern, legacy])

    items, total = await ApprovalService.list_requests(db, entity_id=None)

    assert [item.id for item in items] == [legacy.id]
    assert total == 1


async def test_pending_queue_is_scoped_to_the_callers_company() -> None:
    accountant = User(
        id=uuid.uuid4(),
        email="acc@example.com",
        hashed_password="h",
        display_name="Accountant",
        role="accountant",
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )
    mine = _request(linked_entity=ENTITY_A)
    theirs = _request(linked_entity=ENTITY_B)
    db = _ApprovalDb([mine, theirs], user=accountant)

    pending = await ApprovalService.get_pending_approvals(
        db, accountant.id, entity_id=ENTITY_A
    )

    # Both requests sit at level 1, which an accountant may decide — only the
    # company scope separates them.
    assert [item.id for item in pending] == [mine.id]


def _clear_overrides() -> None:
    app.dependency_overrides.pop(entity_scope, None)
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


def test_pending_route_hands_the_resolved_scope_to_the_service() -> None:
    app.dependency_overrides[entity_scope] = lambda: ENTITY_A
    try:
        with patch(
            "src.routes.approvals.ApprovalService.get_pending_approvals",
            new_callable=AsyncMock,
            return_value=[],
        ) as service:
            response = TestClient(app).get("/api/v1/approvals/pending")
    finally:
        _clear_overrides()

    assert response.status_code == 200, response.text
    assert service.await_args.kwargs["entity_id"] == ENTITY_A


def test_list_route_hands_the_resolved_scope_to_the_service() -> None:
    app.dependency_overrides[entity_scope] = lambda: ENTITY_A
    try:
        with patch(
            "src.routes.approvals.ApprovalService.list_requests",
            new_callable=AsyncMock,
            return_value=([], 0),
        ) as service:
            response = TestClient(app).get("/api/v1/approvals/")
    finally:
        _clear_overrides()

    assert response.status_code == 200, response.text
    assert service.await_args.kwargs["entity_id"] == ENTITY_A


# ---------------------------------------------------------------------------
# 1ab2ddb9 — aged receivables applies the resolved entity predicate
# ---------------------------------------------------------------------------


def _invoice(reference: str, entity_id: uuid.UUID | None, total: int = 10_000):
    return SimpleNamespace(
        id=uuid.uuid4(),
        reference=reference,
        entity_id=entity_id,
        due_date=date(2026, 6, 1),
        total=total,
        credit_notes=[],
        contact=SimpleNamespace(name=f"{reference} customer"),
    )


class _AgingDb:
    """Answers the entity/opening queries and applies the invoice scope."""

    def __init__(self, invoices, *, active_entities):
        self.invoices = invoices
        self.active_entities = list(active_entities)
        self.statements: list[object] = []

    async def get(self, model, pk):
        return SimpleNamespace(
            id=pk,
            name="Alpha Ltd",
            framework="uk-gaap",
            accounting_basis="accrual",
        )

    async def execute(self, stmt):
        self.statements.append(stmt)
        sql = str(stmt)
        if "FROM entities" in sql:
            return _Rows(rows=self.active_entities)
        if "FROM invoices" in sql:
            wanted = [
                value
                for key, value in stmt.compile().params.items()
                if key.startswith("entity_id")
            ]
            wanted_entity = wanted[0] if wanted else None
            return _Rows(
                rows=[
                    invoice
                    for invoice in self.invoices
                    if invoice.entity_id == wanted_entity
                ]
            )
        # Opening items (only queried for a scoped report).
        return _Rows(rows=[])


def _aging_request() -> ReportRunRequest:
    return ReportRunRequest(
        template_name="aged_ar",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 6, 30),
    )


async def test_ar_aging_excludes_a_foreign_entity_invoice() -> None:
    mine = _invoice("INV-A", ENTITY_A)
    theirs = _invoice("INV-B", ENTITY_B)
    db = _AgingDb([mine, theirs], active_entities=[ENTITY_A])

    report = await ReportService.run_ar_aging(
        db, _aging_request(), entity_id=ENTITY_A
    )

    references = [line.invoice_reference for line in report.lines]
    assert references == ["INV-A"]
    # The foreign invoice's amount, counterparty and reference never enter.
    assert report.total_outstanding == mine.total
    assert "INV-B" not in references
    assert "INV-B customer" not in [line.contact_name for line in report.lines]


async def test_ar_aging_unscoped_reads_only_the_legacy_null_book() -> None:
    modern = _invoice("INV-MODERN", ENTITY_A)
    legacy = _invoice("INV-LEGACY", None)
    db = _AgingDb([modern, legacy], active_entities=[ENTITY_A])

    report = await ReportService.run_ar_aging(db, _aging_request(), entity_id=None)

    assert [line.invoice_reference for line in report.lines] == ["INV-LEGACY"]
    invoice_stmt = next(s for s in db.statements if "FROM invoices" in str(s))
    assert "invoices.entity_id IS NULL" in str(invoice_stmt)


async def test_ar_aging_invoice_query_carries_the_entity_predicate() -> None:
    """The SQL itself, not only the fake's evaluation: the predicate is there."""
    db = _AgingDb([], active_entities=[ENTITY_A])

    await ReportService.run_ar_aging(db, _aging_request(), entity_id=ENTITY_A)

    invoice_stmt = next(s for s in db.statements if "FROM invoices" in str(s))
    assert "invoices.entity_id = :entity_id_1" in str(invoice_stmt)


# ---------------------------------------------------------------------------
# 0c522ba1 — Formance posted-transaction scope is entity filtered
# ---------------------------------------------------------------------------


class _ExecuteDb:
    def __init__(self, value=None):
        self.value = value
        self.statements: list[object] = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        return _Rows(rows=[])


async def test_formance_scope_ids_are_filtered_by_entity() -> None:
    db = _ExecuteDb()

    await formance_reports._load_scope_ids(db, ENTITY_A)

    sql = str(db.statements[0])
    assert "transactions.entity_id = :entity_id_1" in sql
    assert db.statements[0].compile().params["entity_id_1"] == ENTITY_A


async def test_formance_scope_ids_for_none_are_the_legacy_null_rows() -> None:
    db = _ExecuteDb()

    await formance_reports._load_scope_ids(db, None)

    sql = str(db.statements[0])
    assert "transactions.entity_id IS NULL" in sql
    assert "transactions.entity_id =" not in sql


async def test_pl_flows_thread_the_entity_scope(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def _coa(db, *, entity_id=None):
        return {}, {}

    async def _scope(db, entity_id=None):
        seen["entity_id"] = entity_id
        return set()

    async def _flows(ledger, scope_ids, start, end, *, transactions=None):
        return {}, {}

    monkeypatch.setattr(formance_reports, "_load_coa", _coa)
    monkeypatch.setattr(formance_reports, "_load_scope_ids", _scope)
    monkeypatch.setattr(formance_reports, "_period_flows", _flows)

    await formance_reports._pl_net_flows(
        AsyncMock(), "main", ENTITY_A, None, None
    )

    assert seen["entity_id"] == ENTITY_A


@pytest.mark.parametrize("report", ["generate_cash_flow", "generate_funds"])
async def test_statement_reports_thread_the_entity_scope(monkeypatch, report) -> None:
    seen: dict[str, object] = {}

    async def _coa(db, *, entity_id=None):
        return {}, {}

    async def _scope(db, entity_id=None):
        seen["entity_id"] = entity_id
        return set()

    async def _flows(ledger, scope_ids, start, end, *, transactions=None):
        return {}, {}

    async def _balances(ledger, class_map):
        return {}

    monkeypatch.setattr(formance_reports, "_load_coa", _coa)
    monkeypatch.setattr(formance_reports, "_load_scope_ids", _scope)
    monkeypatch.setattr(formance_reports, "_period_flows", _flows)
    monkeypatch.setattr(formance_reports, "_ledger_balances", _balances)

    await getattr(formance_reports, report)(
        AsyncMock(), "main", None, None, ENTITY_A
    )

    assert seen["entity_id"] == ENTITY_A


# ---------------------------------------------------------------------------
# 6d36c1ba — ledger outbox read is scoped through the transaction
# ---------------------------------------------------------------------------


def _outbox_row(reference: str) -> LedgerOutbox:
    return LedgerOutbox(
        id=uuid.uuid4(),
        transaction_id=uuid.uuid4(),
        ledger="main",
        reference=reference,
        payload={"reference": reference, "postings": []},
        status="failed",
        attempts=1,
        last_error=None,
        created_at=NOW,
    )


class _OutboxDb:
    """Applies the transaction join's entity predicate to real rows."""

    def __init__(self, rows, owners):
        self.rows = rows
        self.owners = owners
        self.statements: list[object] = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        wanted = _wanted_entity(stmt)
        matched = [r for r in self.rows if self.owners[r.transaction_id] == wanted]
        if "count(*)" in str(stmt):
            return _Rows(one=len(matched))
        return _Rows(rows=matched)


def test_outbox_read_hides_another_companys_journal_payloads() -> None:
    mine = _outbox_row("JE-A")
    theirs = _outbox_row("JE-B")
    owners = {mine.transaction_id: ENTITY_A, theirs.transaction_id: ENTITY_B}
    db = _OutboxDb([mine, theirs], owners)

    app.dependency_overrides[entity_scope] = lambda: ENTITY_A
    app.dependency_overrides[get_db] = lambda: db
    try:
        response = TestClient(app).get("/api/v1/ledger-outbox")
    finally:
        _clear_overrides()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert [item["reference"] for item in body["items"]] == ["JE-A"]
    assert "JE-B" not in response.text
    # The scope is derived through the transaction, not read from the row.
    assert "JOIN transactions" in str(db.statements[0])
    assert "transactions.entity_id = :entity_id_1" in str(db.statements[0])


def test_outbox_keeps_the_owner_admin_gate() -> None:
    viewer = SimpleNamespace(id=uuid.uuid4(), role="viewer", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: viewer
    try:
        response = TestClient(app).get("/api/v1/ledger-outbox")
    finally:
        _clear_overrides()

    assert response.status_code == 403
