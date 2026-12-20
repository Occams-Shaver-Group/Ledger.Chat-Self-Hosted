"""Contract F3 — ``inventory_unmanaged`` flag + visible P&L caveat (D8).

Covers migration 066 (revision chain and recorded operations), the model
default and ``EntityResponse`` serialisation, the clearing rule in
``EntityService.update_entity`` (true is always allowed; true -> false only
with at least one managed inventory item; false -> false is a no-op), the
route-level PATCH/GET responses, and the P&L caveat attached by ``run_pl`` on
both the accrual and cash-basis paths (figures unchanged, caveats default
empty).
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.models.entity import Entity
from src.models.user import User
from src.services.entity_service import EntityService, EntityServiceError
from src.services.formatting import format_pence
from src.services.report_presentation import labels_for
from src.services.report_service import (
    INVENTORY_UNMANAGED_CAVEAT_MESSAGE,
    ReportService,
    _assemble_pl,
    _attach_pl_caveats,
)
from src.services.tool_executor import ToolExecutor
from src.validators.entity import EntityResponse, EntityUpdate
from src.validators.report import ReportCaveat, ReportRunRequest

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


# ---------------------------------------------------------------------------
# Migration 066
# ---------------------------------------------------------------------------


def _load_migration_066():
    path = VERSIONS / "066_entity_inventory_unmanaged.py"
    spec = importlib.util.spec_from_file_location("migration_066", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_column(self, table_name, column, **kw):
        self.calls.append(("add_column", table_name, column, kw))

    def drop_column(self, table_name, column_name, **kw):
        self.calls.append(("drop_column", table_name, column_name, kw))


def test_migration_066_sits_on_065_and_adds_then_drops_the_column() -> None:
    migration = _load_migration_066()
    assert migration.revision == "066"
    assert migration.down_revision == "065"

    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    assert len(recorder.calls) == 1
    kind, table, column, _kw = recorder.calls[0]
    assert kind == "add_column"
    assert table == "entities"
    assert column.name == "inventory_unmanaged"
    assert isinstance(column.type, sa.Boolean)
    assert column.nullable is False
    assert str(column.server_default.arg).strip() == "false"
    assert "D8" in (column.comment or "")

    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()
    assert recorder.calls == [
        ("drop_column", "entities", "inventory_unmanaged", {})
    ]


# ---------------------------------------------------------------------------
# Model default and EntityResponse
# ---------------------------------------------------------------------------


def _make_entity(**overrides) -> Entity:
    defaults = {
        "id": uuid.uuid4(),
        "name": "Acme Stock Ltd",
        "legal_type": "limited_company",
        "framework": "uk-gaap",
        "fiscal_year_start": "04-06",
        "vat_registered": False,
        "vat_number": None,
        "vat_scheme": None,
        "currency": "GBP",
        "jurisdiction": "GB",
        "tax_system": "vat",
        "accounting_basis": "accrual",
        "ledger_name": "entity-acme1234",
        "created_by": uuid.uuid4(),
        "is_active": True,
        "created_at": NOW,
        "updated_at": NOW,
    }
    defaults.update(overrides)
    return Entity(**defaults)


def test_model_column_is_not_null_default_false_with_d8_comment() -> None:
    column = Entity.__table__.c.inventory_unmanaged
    assert column.nullable is False
    assert column.default is not None
    assert column.default.arg is False
    assert str(column.server_default.arg).strip() == "false"
    assert "D8" in column.comment


def test_entity_response_serialises_inventory_unmanaged() -> None:
    row = _make_entity(inventory_unmanaged=True)
    response = EntityResponse.model_validate(row)
    assert response.inventory_unmanaged is True
    assert response.model_dump()["inventory_unmanaged"] is True

    # A freshly built ORM row has no value until flushed/defaulted.
    fresh = _make_entity()
    fresh_response = EntityResponse.model_validate(fresh)
    assert fresh_response.inventory_unmanaged is False
    assert fresh_response.model_dump()["inventory_unmanaged"] is False


def test_entity_update_accepts_inventory_unmanaged_and_defaults_to_none() -> None:
    assert EntityUpdate().inventory_unmanaged is None
    assert EntityUpdate(inventory_unmanaged=True).inventory_unmanaged is True
    assert EntityUpdate(inventory_unmanaged=False).inventory_unmanaged is False


# ---------------------------------------------------------------------------
# Entity update clearing rule
# ---------------------------------------------------------------------------


class _ScalarResult:
    def __init__(self, value=None) -> None:
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _UpdateSession:
    """Session double for update_entity: entity lookup + inventory check."""

    def __init__(self, entity: Entity, inventory_item_id=None) -> None:
        self.entity = entity
        self.inventory_item_id = inventory_item_id
        self.queries: list[str] = []
        self.commits = 0
        self.refreshes = 0

    async def execute(self, statement):
        sql = str(statement)
        self.queries.append(sql)
        if "inventory_items" in sql:
            return _ScalarResult(self.inventory_item_id)
        return _ScalarResult(self.entity)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        self.refreshes += 1


@pytest.mark.asyncio
async def test_setting_inventory_unmanaged_true_is_allowed() -> None:
    entity = _make_entity(inventory_unmanaged=False)
    db = _UpdateSession(entity)

    updated = await EntityService.update_entity(
        db, entity.id, EntityUpdate(inventory_unmanaged=True)
    )

    assert updated.inventory_unmanaged is True
    assert db.commits == 1
    assert not any("inventory_items" in sql for sql in db.queries)


@pytest.mark.asyncio
async def test_clearing_true_to_false_without_items_is_refused_422() -> None:
    entity = _make_entity(inventory_unmanaged=True)
    db = _UpdateSession(entity, inventory_item_id=None)

    with pytest.raises(EntityServiceError) as raised:
        await EntityService.update_entity(
            db, entity.id, EntityUpdate(inventory_unmanaged=False)
        )

    exc = raised.value
    assert exc.status_code == 422
    assert exc.error_type == "inventory_support_required"
    assert exc.message == (
        "inventory_unmanaged can be cleared only when the entity has "
        "managed inventory items"
    )
    assert entity.inventory_unmanaged is True
    assert db.commits == 0
    assert any("inventory_items" in sql for sql in db.queries)


@pytest.mark.asyncio
async def test_clearing_true_to_false_with_one_item_is_allowed() -> None:
    entity = _make_entity(inventory_unmanaged=True)
    db = _UpdateSession(entity, inventory_item_id=uuid.uuid4())

    updated = await EntityService.update_entity(
        db, entity.id, EntityUpdate(inventory_unmanaged=False)
    )

    assert updated.inventory_unmanaged is False
    assert db.commits == 1
    assert any("inventory_items" in sql for sql in db.queries)


@pytest.mark.asyncio
async def test_false_to_false_is_allowed_and_skips_the_inventory_check() -> None:
    entity = _make_entity(inventory_unmanaged=False)
    db = _UpdateSession(entity, inventory_item_id=None)

    updated = await EntityService.update_entity(
        db, entity.id, EntityUpdate(inventory_unmanaged=False)
    )

    assert updated.inventory_unmanaged is False
    assert db.commits == 1
    assert not any("inventory_items" in sql for sql in db.queries)


@pytest.mark.asyncio
async def test_explicit_null_leaves_the_flag_untouched() -> None:
    entity = _make_entity(inventory_unmanaged=True)
    db = _UpdateSession(entity, inventory_item_id=None)

    updated = await EntityService.update_entity(
        db, entity.id, EntityUpdate(inventory_unmanaged=None)
    )

    assert updated.inventory_unmanaged is True
    assert db.commits == 1
    assert not any("inventory_items" in sql for sql in db.queries)


# ---------------------------------------------------------------------------
# Route-level PATCH / GET
# ---------------------------------------------------------------------------


def _make_user(role: str = "owner") -> User:
    return User(
        id=uuid.uuid4(),
        email="owner@acme.test",
        hashed_password="h",
        display_name="Owner",
        role=role,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _override_auth(user: User) -> None:
    from src.middleware.auth import get_current_user

    app.dependency_overrides[get_current_user] = lambda: user


def test_patch_entity_route_accepts_inventory_unmanaged_and_returns_it() -> None:
    entity = _make_entity(inventory_unmanaged=True)
    _override_auth(_make_user("owner"))
    try:
        with patch(
            "src.routes.entities.EntityService.update_entity",
            new_callable=AsyncMock,
        ) as mock_update:
            mock_update.return_value = entity
            with TestClient(app) as client:
                response = client.patch(
                    f"/api/v1/entities/{entity.id}",
                    json={"inventory_unmanaged": True},
                )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    body = response.json()
    assert body["inventory_unmanaged"] is True
    mock_update.assert_awaited_once()
    sent = mock_update.await_args.args[2]
    assert isinstance(sent, EntityUpdate)
    assert sent.inventory_unmanaged is True
    assert mock_update.await_args.args[1] == entity.id


def test_patch_entity_route_surfaces_the_clearing_refusal_as_422() -> None:
    entity = _make_entity(inventory_unmanaged=True)
    _override_auth(_make_user("owner"))
    refusal = EntityServiceError(
        "inventory_unmanaged can be cleared only when the entity has "
        "managed inventory items",
        status_code=422,
        error_type="inventory_support_required",
    )
    try:
        with patch(
            "src.routes.entities.EntityService.update_entity",
            new_callable=AsyncMock,
        ) as mock_update:
            mock_update.side_effect = refusal
            with TestClient(app) as client:
                response = client.patch(
                    f"/api/v1/entities/{entity.id}",
                    json={"inventory_unmanaged": False},
                )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422
    assert "managed inventory items" in response.json()["detail"]


def test_get_entities_route_exposes_inventory_unmanaged() -> None:
    entity = _make_entity(inventory_unmanaged=True)
    try:
        with patch(
            "src.routes.entities.EntityService.list_entities",
            new_callable=AsyncMock,
        ) as mock_list:
            mock_list.return_value = [entity]
            with TestClient(app) as client:
                response = client.get("/api/v1/entities/")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    rows = response.json()
    assert len(rows) == 1
    assert rows[0]["inventory_unmanaged"] is True


# ---------------------------------------------------------------------------
# P&L caveat
# ---------------------------------------------------------------------------


def _report_entity(
    *,
    inventory_unmanaged=False,
    basis: str = "accrual",
    framework: str = "uk-gaap",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Acme Widgets Ltd",
        is_active=True,
        framework=framework,
        accounting_basis=basis,
        fiscal_year_start="04-06",
        jurisdiction="GB",
        tax_system="vat",
        currency="GBP",
        inventory_unmanaged=inventory_unmanaged,
    )


def _db(entity: SimpleNamespace | None = None, transactions=None) -> AsyncMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(transactions or [])
    result.scalars.return_value.first.return_value = None
    result.all.return_value = []
    result.scalar_one_or_none.return_value = entity
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    db.get = AsyncMock(return_value=entity)
    return db


def _pl_request(entity_id) -> ReportRunRequest:
    return ReportRunRequest(
        template_name="profit_and_loss",
        start_date=date(2026, 4, 6),
        end_date=date(2026, 6, 30),
        entity_id=entity_id,
    )


def _revenue_transaction(amount: int) -> SimpleNamespace:
    account = SimpleNamespace(
        id=uuid.uuid4(),
        code="4000",
        name="Sales",
        category="Revenue",
        type="Revenue",
    )
    posting = SimpleNamespace(
        account=account, credit_amount=amount, debit_amount=0
    )
    return SimpleNamespace(postings=[posting])


def _assembled_pl() -> object:
    return _assemble_pl(
        {},
        {},
        data=ReportRunRequest(
            template_name="profit_and_loss",
            start_date=date(2026, 4, 6),
            end_date=date(2026, 6, 30),
        ),
        labels=labels_for("uk-gaap"),
        basis="accrual",
        framework="uk-gaap",
    )


def test_report_caveat_defaults_severity_to_warning() -> None:
    caveat = ReportCaveat(code="inventory_unmanaged", message="m")
    assert caveat.severity == "warning"
    assert caveat.model_dump() == {
        "code": "inventory_unmanaged",
        "message": "m",
        "severity": "warning",
    }


def test_assemble_pl_defaults_caveats_empty_and_helper_appends_once() -> None:
    report = _assembled_pl()
    assert report.caveats == []
    assert "caveats" in report.model_dump()

    returned = _attach_pl_caveats(
        report, SimpleNamespace(inventory_unmanaged=True)
    )
    assert returned is report
    assert [c.code for c in report.caveats] == ["inventory_unmanaged"]
    assert report.caveats[0].message == INVENTORY_UNMANAGED_CAVEAT_MESSAGE
    assert report.caveats[0].severity == "warning"
    # Figures are untouched by the caveat.
    assert report.gross_profit == 0
    assert report.net_profit == 0

    flagged_false = _attach_pl_caveats(
        _assembled_pl(), SimpleNamespace(inventory_unmanaged=False)
    )
    assert flagged_false.caveats == []
    missing_attr = _attach_pl_caveats(_assembled_pl(), SimpleNamespace())
    assert missing_attr.caveats == []
    assert _attach_pl_caveats(_assembled_pl(), None).caveats == []


@pytest.mark.asyncio
async def test_run_pl_accrual_attaches_caveat_and_keeps_figures() -> None:
    entity = _report_entity(inventory_unmanaged=True)
    db = _db(entity, transactions=[_revenue_transaction(100_000)])

    report = await ReportService.run_pl(
        db, _pl_request(entity.id), entity_id=entity.id
    )

    assert report.basis == "accrual"
    assert [c.code for c in report.caveats] == ["inventory_unmanaged"]
    assert report.caveats[0].message == INVENTORY_UNMANAGED_CAVEAT_MESSAGE
    assert report.caveats[0].severity == "warning"
    assert report.revenue.subtotal == 100_000
    assert report.gross_profit == 100_000
    assert report.net_profit == 100_000


@pytest.mark.asyncio
async def test_run_pl_without_flag_or_without_entity_has_empty_caveats() -> None:
    entity = _report_entity(inventory_unmanaged=False)
    report = await ReportService.run_pl(
        _db(entity), _pl_request(entity.id), entity_id=entity.id
    )
    assert report.caveats == []

    db = _db(None)
    unscoped = await ReportService.run_pl(
        db, _pl_request(None), entity_id=None
    )
    assert unscoped.caveats == []
    db.get.assert_not_called()


@pytest.mark.asyncio
async def test_run_pl_cash_basis_attaches_the_same_caveat() -> None:
    entity = _report_entity(inventory_unmanaged=True, basis="cash")
    report = await ReportService.run_pl(
        _db(entity), _pl_request(entity.id), entity_id=entity.id
    )

    assert report.basis == "cash"
    assert report.cash_basis is not None
    assert [c.code for c in report.caveats] == ["inventory_unmanaged"]
    assert report.caveats[0].message == INVENTORY_UNMANAGED_CAVEAT_MESSAGE


@pytest.mark.asyncio
async def test_run_pl_cash_basis_without_flag_has_empty_caveats() -> None:
    entity = _report_entity(inventory_unmanaged=False, basis="cash")
    report = await ReportService.run_pl(
        _db(entity), _pl_request(entity.id), entity_id=entity.id
    )

    assert report.basis == "cash"
    assert report.caveats == []


@pytest.mark.asyncio
async def test_run_route_returns_the_caveat_in_json() -> None:
    entity = _report_entity(inventory_unmanaged=True)
    app.dependency_overrides[get_db] = lambda: _db(entity)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/reports/run",
                json={
                    "template_name": "profit_and_loss",
                    "start_date": "2026-04-06",
                    "end_date": "2026-06-30",
                    "entity_id": str(entity.id),
                },
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    caveats = response.json()["report"]["caveats"]
    assert caveats == [
        {
            "code": "inventory_unmanaged",
            "message": INVENTORY_UNMANAGED_CAVEAT_MESSAGE,
            "severity": "warning",
        }
    ]


@pytest.mark.asyncio
async def test_run_route_without_flag_returns_an_empty_caveat_list() -> None:
    entity = _report_entity(inventory_unmanaged=False)
    app.dependency_overrides[get_db] = lambda: _db(entity)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/reports/run",
                json={
                    "template_name": "profit_and_loss",
                    "start_date": "2026-04-06",
                    "end_date": "2026-06-30",
                    "entity_id": str(entity.id),
                },
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200
    assert response.json()["report"]["caveats"] == []


# ---------------------------------------------------------------------------
# MCP / chat report.run surface
# ---------------------------------------------------------------------------


class _ToolDb:
    """Session double for ``ToolExecutor.execute(..., 'report.run', ...)``."""

    def __init__(self, entity, transactions=None) -> None:
        self.entity = entity
        self.transactions = list(transactions or [])
        self.get = AsyncMock(return_value=entity)

    async def execute(self, stmt):
        sql = str(stmt).lower()
        table = sql.split("from ", 1)[1].split()[0] if "from " in sql else ""
        if table == "transactions":
            rows = self.transactions
        elif table == "entities":
            rows = [self.entity]
        else:
            rows = []
        result = MagicMock()
        result.scalars.return_value.all.return_value = rows
        result.scalars.return_value.first.return_value = rows[0] if rows else None
        result.scalar_one_or_none.return_value = self.entity
        result.all.return_value = []
        return result


async def _run_mcp_pl(entity, transactions=None) -> dict:
    db = _ToolDb(entity, transactions=transactions)
    return await ToolExecutor.execute(
        db,
        "report.run",
        {
            "report_type": "profit_and_loss",
            "start_date": "2026-04-06",
            "end_date": "2026-06-30",
        },
    )


@pytest.mark.asyncio
async def test_report_run_mcp_surfaces_the_caveat_for_an_unmanaged_entity() -> None:
    entity = _report_entity(inventory_unmanaged=True)
    result = await _run_mcp_pl(entity, transactions=[_revenue_transaction(100_000)])

    assert result["success"] is True, result
    payload = result["result"]
    assert payload["caveats"] == [
        {
            "code": "inventory_unmanaged",
            "message": INVENTORY_UNMANAGED_CAVEAT_MESSAGE,
            "severity": "warning",
        }
    ]
    formatted = payload["formatted"]
    assert INVENTORY_UNMANAGED_CAVEAT_MESSAGE in formatted
    assert "unmanaged" in formatted
    assert "COGS" in formatted
    # Figures are unchanged: the same £1,000 revenue the REST report carries.
    assert format_pence(100_000) in formatted


@pytest.mark.asyncio
async def test_report_run_mcp_omits_the_caveat_for_a_managed_entity() -> None:
    entity = _report_entity(inventory_unmanaged=False)
    result = await _run_mcp_pl(entity, transactions=[_revenue_transaction(100_000)])

    assert result["success"] is True, result
    payload = result["result"]
    assert payload["caveats"] == []
    formatted = payload["formatted"]
    assert "Inventory is unmanaged" not in formatted
    assert "COGS is not calculated" not in formatted
    assert format_pence(100_000) in formatted


@pytest.mark.asyncio
async def test_report_run_mcp_cash_basis_unmanaged_entity_carries_the_caveat() -> None:
    entity = _report_entity(inventory_unmanaged=True, basis="cash")
    result = await _run_mcp_pl(entity)

    assert result["success"] is True, result
    payload = result["result"]
    assert [c["code"] for c in payload["caveats"]] == ["inventory_unmanaged"]
    assert INVENTORY_UNMANAGED_CAVEAT_MESSAGE in payload["formatted"]
    assert "Basis:" in payload["formatted"]
