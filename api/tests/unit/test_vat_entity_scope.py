"""Kolega M29 — a VAT period and return belong to exactly one company.

The defect: ``vat_periods``/``vat_returns`` had no company scope and
``calculate_return`` selected every posted/reversed transaction in the date
range. On a multi-entity deployment one company's 9-box return therefore
added up every company's books.

These tests drive the REAL service through a session double that evaluates
the statement's own entity predicate (compiled from the model, so a missing
predicate means "return every row"). Removing the filter makes the boxes
double-count and the assertions fail — the regression is behavioural, not a
string match on the SQL.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from src.config.database import get_db
from src.index import app
from src.models.account import Account
from src.models.entity import Entity
from src.models.transaction import Posting, Transaction
from src.models.vat import VatPeriod, VatReturn
from src.services.tool_executor import ToolExecutor
from src.services.vat_service import (
    VatPeriodExistsError,
    VatPeriodNotFoundError,
    VatReturnNotFoundError,
    VatService,
    VatServiceError,
    resolve_vat_scope,
)
from src.validators.vat import (
    VatAuditResponse,
    VatPeriodCreate,
    VatPeriodResponse,
    VatReturnCalculationResponse,
    VatReturnResponse,
)

NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)
MISSING = object()


# ---------------------------------------------------------------------------
# A session double that honours the compiled entity predicate
# ---------------------------------------------------------------------------


class _Result:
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

    def scalar_one(self):
        return len(self._rows)


class _Session:
    """Answers the queries ``VatService`` makes; applies the entity filter.

    ``entities`` are returned for the active-entity / explicit-id lookups,
    ``existing_period_ids`` for the duplicate-period lookup, and
    ``transactions`` filtered by the predicate the service actually built.
    """

    def __init__(
        self,
        *,
        transactions=(),
        entities=(),
        existing_period_ids=(),
        period: Optional[VatPeriod] = None,
    ) -> None:
        self.transactions = list(transactions)
        self.entities = list(entities)
        self.existing_period_ids = list(existing_period_ids)
        self.period = period
        self.added: list = []
        self.statements: list[str] = []
        self.commits = 0

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        if "FROM entities" in sql:
            return _Result(self._scoped_entities(stmt, sql))
        if "FROM transactions" in sql:
            return _Result(self._scoped_transactions(stmt, sql))
        if "vat_periods" in sql:
            if "count(" in sql:
                return _Result([0] * len(self.existing_period_ids))
            return _Result(self.existing_period_ids)
        return _Result([])

    def _scoped_entities(self, stmt, sql: str):
        """Apply the entity predicates the resolver actually built.

        ``get_active_entity`` filters ``is_active IS true``; an explicit-id
        lookup filters ``id = :...``.  A double that ignored either would
        make an INACTIVE company look active and the refusal untestable.
        """
        rows = list(self.entities)
        if "entities.is_active IS true" in sql:
            rows = [e for e in rows if e.is_active]
        if "SELECT entities.id" in sql and "entities.name" not in sql:
            # The "do any company rows exist?" probe selects ONLY the id
            # column; select(Entity) also starts with entities.id but carries
            # every other column too.
            return [e.id for e in rows]
        if "entities.id = " in sql:
            params = stmt.compile(dialect=postgresql.dialect()).params
            wanted = {
                value
                for value in params.values()
                if isinstance(value, uuid.UUID)
            }
            if wanted:
                rows = [e for e in rows if e.id in wanted]
        return rows

    def _scoped_transactions(self, stmt, sql: str):
        if "transactions.entity_id IS NULL" in sql:
            return [t for t in self.transactions if t.entity_id is None]
        scope = stmt.compile(dialect=postgresql.dialect()).params.get(
            "entity_id_1", MISSING
        )
        if scope is not MISSING:
            return [t for t in self.transactions if t.entity_id == scope]
        # No entity predicate at all: the pre-fix behaviour, every book.
        return list(self.transactions)

    async def get(self, model, pk, **kwargs):
        if model is VatPeriod:
            return self.period
        return None

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass

    async def refresh(self, obj, attribute_names=None) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        if getattr(obj, "created_at", None) is None:
            obj.created_at = NOW
        if isinstance(obj, VatPeriod) and obj.status is None:
            obj.status = "open"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _entity(name: str, *, active: bool = True) -> Entity:
    return Entity(
        id=uuid.uuid4(),
        name=name,
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        vat_scheme="standard",
        currency="GBP",
        ledger_name=f"entity-{name.lower()}",
        created_by=uuid.uuid4(),
        is_active=active,
        created_at=NOW,
        updated_at=NOW,
    )


def _period(entity_id: Optional[uuid.UUID], **overrides) -> VatPeriod:
    defaults = {
        "id": uuid.uuid4(),
        "entity_id": entity_id,
        "start_date": date(2026, 4, 1),
        "end_date": date(2026, 6, 30),
        "scheme": "standard",
        "flat_rate_percentage": None,
        "status": "open",
        "created_at": NOW,
    }
    defaults.update(overrides)
    return VatPeriod(**defaults)


def _journal(txn_id: uuid.UUID, entity_id: Optional[uuid.UUID]) -> Transaction:
    """One balanced sale+purchase journal worth box1=2000, box4=1000."""

    def account(code: str, category: str) -> Account:
        return Account(
            id=uuid.uuid4(),
            code=code,
            name=f"Account {code}",
            category=category,
            type=category,
            vat_rate=None,
            is_active=True,
        )

    ar = account("1100", "Asset")
    revenue = account("4000", "Revenue")
    output_vat = account("2210", "Liability")
    expense = account("5000", "Expense")
    input_vat = account("2220", "Liability")
    bank = account("1200", "Asset")

    def posting(acct: Account, debit: int, credit: int) -> Posting:
        return Posting(
            id=uuid.uuid4(),
            transaction_id=txn_id,
            account_id=acct.id,
            debit_amount=debit,
            credit_amount=credit,
            account=acct,
            vat_lines=[],
        )

    return Transaction(
        id=txn_id,
        entity_id=entity_id,
        reference=f"JE-2026-{txn_id.hex[:4]}",
        description="sale and purchase",
        status="posted",
        effective_date=date(2026, 5, 15),
        total_amount=12000,
        currency="GBP",
        recorded_at=NOW,
        created_at=NOW,
        updated_at=NOW,
        postings=[
            posting(ar, 12000, 0),
            posting(revenue, 0, 10000),
            posting(output_vat, 0, 2000),
            posting(expense, 5000, 0),
            posting(input_vat, 1000, 0),
            posting(bank, 0, 6000),
        ],
    )


# ---------------------------------------------------------------------------
# The return sums one book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_period_sums_only_its_own_companys_transactions() -> None:
    """Company A's period must not include company B's journal."""
    a, b = _entity("alpha"), _entity("beta")
    period = _period(a.id)
    db = _Session(
        transactions=[_journal(uuid.uuid4(), a.id), _journal(uuid.uuid4(), b.id)],
        period=period,
    )

    result = await VatService.calculate_return(db, period.id)

    # A single journal: output 2000, input 1000, sales 10000, purchases 5000.
    assert result.vat_return.box1 == 2000, "company B's VAT leaked into A's return"
    assert result.vat_return.box4 == 1000
    assert result.vat_return.box6 == 10000
    assert result.vat_return.box7 == 5000
    assert result.vat_return.box5 == 1000
    assert len(result.audit.entries) == 2

    created = next(r for r in db.added if isinstance(r, VatReturn))
    assert created.entity_id == a.id


@pytest.mark.asyncio
async def test_a_legacy_period_sums_only_legacy_transactions() -> None:
    """A NULL-scoped period is the legacy book — never "all companies"."""
    a = _entity("alpha")
    period = _period(None)
    db = _Session(
        transactions=[_journal(uuid.uuid4(), None), _journal(uuid.uuid4(), a.id)],
        period=period,
    )

    result = await VatService.calculate_return(db, period.id)

    assert result.vat_return.box1 == 2000
    assert result.vat_return.box6 == 10000
    created = next(r for r in db.added if isinstance(r, VatReturn))
    assert created.entity_id is None


@pytest.mark.asyncio
async def test_another_companys_period_is_a_404() -> None:
    """An explicit caller scope cannot calculate another company's period."""
    a, b = _entity("alpha"), _entity("beta")
    period = _period(a.id)

    with pytest.raises(VatPeriodNotFoundError):
        await VatService.calculate_return(
            _Session(period=period), period.id, entity_id=b.id
        )


@pytest.mark.asyncio
async def test_recalculating_repairs_the_returns_scope() -> None:
    """A legacy return amended by a scoped period takes the period's scope."""
    a = _entity("alpha")
    period = _period(a.id)
    legacy_return = VatReturn(period_id=period.id, entity_id=None, created_at=NOW)
    period.returns = [legacy_return]
    db = _Session(transactions=[_journal(uuid.uuid4(), a.id)], period=period)

    await VatService.calculate_return(db, period.id)

    assert legacy_return.entity_id == a.id


# ---------------------------------------------------------------------------
# Creating and listing periods
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_period_stamps_the_explicit_entity() -> None:
    a = _entity("alpha")
    db = _Session(entities=[a])

    response = await VatService.create_period(
        db,
        VatPeriodCreate(
            start_date=date(2026, 4, 1),
            end_date=date(2026, 6, 30),
            scheme="standard",
        ),
        entity_id=a.id,
    )

    created = next(p for p in db.added if isinstance(p, VatPeriod))
    assert created.entity_id == a.id
    assert response.status == "open"


@pytest.mark.asyncio
async def test_create_period_resolves_the_single_active_entity() -> None:
    """An old client that names no company still lands in its only book."""
    a = _entity("alpha")
    db = _Session(entities=[a])

    await VatService.create_period(
        db,
        VatPeriodCreate(
            start_date=date(2026, 4, 1),
            end_date=date(2026, 6, 30),
            scheme="standard",
        ),
    )

    created = next(p for p in db.added if isinstance(p, VatPeriod))
    assert created.entity_id == a.id


@pytest.mark.asyncio
async def test_create_period_refuses_an_ambiguous_deployment() -> None:
    """Two active entities without an explicit choice is a 409, not a guess."""
    db = _Session(entities=[_entity("alpha"), _entity("beta")])

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.create_period(
            db,
            VatPeriodCreate(
                start_date=date(2026, 4, 1),
                end_date=date(2026, 6, 30),
                scheme="standard",
            ),
        )

    assert exc_info.value.status_code == 409
    assert db.added == []


@pytest.mark.asyncio
async def test_create_period_refuses_an_unknown_entity() -> None:
    db = _Session(entities=[])

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.create_period(
            db,
            VatPeriodCreate(
                start_date=date(2026, 4, 1),
                end_date=date(2026, 6, 30),
                scheme="standard",
            ),
            entity_id=uuid.uuid4(),
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_a_repeat_period_for_the_same_company_is_a_409() -> None:
    a = _entity("alpha")
    db = _Session(entities=[a], existing_period_ids=[uuid.uuid4()])

    with pytest.raises(VatPeriodExistsError) as exc_info:
        await VatService.create_period(
            db,
            VatPeriodCreate(
                start_date=date(2026, 4, 1),
                end_date=date(2026, 6, 30),
                scheme="standard",
            ),
            entity_id=a.id,
        )

    assert exc_info.value.status_code == 409
    assert db.added == []


@pytest.mark.asyncio
async def test_list_periods_filters_by_the_entity_predicate() -> None:
    a = _entity("alpha")
    db = _Session()

    await VatService.list_periods(db, entity_id=a.id)

    scoped = [
        sql for sql in db.statements if "FROM vat_periods" in sql
    ]
    assert scoped, "list_periods ran no period query"
    assert all("vat_periods.entity_id = :entity_id_1" in sql for sql in scoped), (
        "the count and the page must be filtered the same way"
    )


def test_the_scope_columns_and_unique_range_index_exist() -> None:
    """The migration's structural half is mirrored on the models."""
    assert "entity_id" in VatPeriod.__table__.c
    assert "entity_id" in VatReturn.__table__.c
    assert "uq_vat_periods_entity_range" in {
        index.name for index in VatPeriod.__table__.indexes
    }


# ---------------------------------------------------------------------------
# The HTTP routes carry the scope to the service
# ---------------------------------------------------------------------------


def _period_response() -> VatPeriodResponse:
    return VatPeriodResponse(
        id=uuid.uuid4(),
        start_date=date(2026, 4, 1),
        end_date=date(2026, 6, 30),
        scheme="standard",
        flat_rate_percentage=None,
        status="open",
        closed_at=None,
        created_at=NOW,
    )


@pytest.mark.asyncio
async def test_create_period_route_forwards_the_entity() -> None:
    """POST /vat/periods accepts a company and hands it to the service."""
    entity_id = uuid.uuid4()
    with patch(
        "src.routes.vat.VatService.create_period", new_callable=AsyncMock
    ) as mock_create:
        mock_create.return_value = _period_response()
        response = TestClient(app).post(
            f"/api/v1/vat/periods?entity_id={entity_id}",
            json={
                "start_date": "2026-04-01",
                "end_date": "2026-06-30",
                "scheme": "standard",
            },
        )

    assert response.status_code == 201
    assert mock_create.await_args.kwargs["entity_id"] == entity_id


@pytest.mark.asyncio
async def test_list_periods_route_forwards_the_entity() -> None:
    entity = _entity("alpha")
    entity_id = entity.id
    _install_db([entity])
    try:
        with patch(
            "src.routes.vat.VatService.list_periods", new_callable=AsyncMock
        ) as mock_list:
            mock_list.return_value = ([], 0)
            response = TestClient(app).get(
                f"/api/v1/vat/periods?entity_id={entity_id}"
            )
    finally:
        _clear_db()

    assert response.status_code == 200
    assert mock_list.await_args.kwargs["entity_id"] == entity_id


@pytest.mark.asyncio
async def test_calculate_route_forwards_the_entity() -> None:
    entity = _entity("alpha")
    entity_id = entity.id
    period_id = uuid.uuid4()
    _install_db([entity])
    try:
        with patch(
            "src.routes.vat.VatService.calculate_return", new_callable=AsyncMock
        ) as mock_calculate:
            mock_calculate.return_value = VatReturnCalculationResponse(
                vat_return=VatReturnResponse(
                    id=uuid.uuid4(),
                    period_id=period_id,
                    box1=0,
                    box2=0,
                    box3=0,
                    box4=0,
                    box5=0,
                    box6=0,
                    box7=0,
                    box8=0,
                    box9=0,
                    submitted_at=None,
                    created_at=NOW,
                ),
                audit=VatAuditResponse(
                    vat_return_id=uuid.uuid4(),
                    period=_period_response(),
                    entries=[],
                    summary={},
                ),
            )
            response = TestClient(app).post(
                f"/api/v1/vat/periods/{period_id}/calculate?entity_id={entity_id}"
            )
    finally:
        _clear_db()

    assert response.status_code == 201
    assert mock_calculate.await_args.kwargs["entity_id"] == entity_id


# ---------------------------------------------------------------------------
# Routes resolve a missing company, and refuse to guess between several
# ---------------------------------------------------------------------------


def _install_db(entities: list[Entity]) -> None:
    """Serve the route's session from ``entities`` for the resolution query."""

    async def _fake_get_db():
        yield _Session(entities=entities)

    app.dependency_overrides[get_db] = _fake_get_db


def _clear_db() -> None:
    app.dependency_overrides.pop(get_db, None)


def test_the_vat_routes_refuse_to_span_companies_when_none_is_named() -> None:
    """A multi-entity deployment must name a company; 409, never every book."""
    _install_db([_entity("alpha"), _entity("beta")])
    try:
        client = TestClient(app)
        responses = [
            client.get("/api/v1/vat/periods"),
            client.get(f"/api/v1/vat/returns/{uuid.uuid4()}"),
            client.get(f"/api/v1/vat/returns/{uuid.uuid4()}/audit"),
            client.post(
                f"/api/v1/vat/returns/{uuid.uuid4()}/adjustment",
                json={"box_number": 4, "amount": 100, "reason": "fuel scale"},
            ),
        ]
    finally:
        _clear_db()

    for response in responses:
        assert response.status_code == 409, response.text
        assert "explicit entity_id" in response.json()["detail"]


@pytest.mark.asyncio
async def test_a_single_active_company_is_resolved_for_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An old client that names no company still gets its only book."""
    a = _entity("alpha")
    _install_db([a])
    listed = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(VatService, "list_periods", listed)
    try:
        response = TestClient(app).get("/api/v1/vat/periods")
    finally:
        _clear_db()

    assert response.status_code == 200
    assert listed.await_args.kwargs["entity_id"] == a.id


def test_zero_active_companies_refuse_instead_of_reading_every_book() -> None:
    """Kolega M29 — companies exist but all are inactive.

    ``resolve_entity_scope`` answers None, and None meant "no entity
    predicate": the listing/read would span every company (and legacy rows)
    with no active company owning the answer. The route must refuse.
    """
    _install_db([_entity("alpha", active=False)])
    listed = AsyncMock(return_value=([], 0))
    with patch.object(VatService, "list_periods", listed):
        try:
            response = TestClient(app).get("/api/v1/vat/periods")
        finally:
            _clear_db()

    assert response.status_code == 409, response.text
    assert "No active entity" in response.json()["detail"]
    listed.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_vat_scope_refuses_when_companies_exist_but_none_are_active() -> None:
    """The tool/create path must not fall back to an unscoped read.

    ``routes/vat`` already 409s; ``resolve_vat_scope`` is what create_period
    and the chat/MCP VAT tools use, and it used to return the legacy NULL
    scope when every company was inactive. NULL means "rows with no
    company", not "every company", but it also let an unscoped return read
    through ``get_return`` — so it must refuse while company rows exist.
    """
    db = _Session(entities=[_entity("alpha", active=False)])
    with pytest.raises(VatServiceError) as exc:
        await resolve_vat_scope(db, None)
    assert exc.value.status_code == 409
    assert "No active entity" in exc.value.message


@pytest.mark.asyncio
async def test_resolve_vat_scope_keeps_the_legacy_scope_with_no_companies() -> None:
    db = _Session(entities=[])
    assert await resolve_vat_scope(db, None) is None


@pytest.mark.asyncio
async def test_an_unscoped_return_read_never_returns_an_entity_owned_return() -> None:
    """M29 tool path: ``get_return(..., entity_id=None)`` must not leak.

    ``_get_return`` is the fetch behind adjustment and audit reads. A NULL
    scope may only match a legacy NULL row; a return that names a company is
    another book's row and answers 404.
    """
    return_id = uuid.uuid4()
    owned = SimpleNamespace(id=return_id, entity_id=uuid.uuid4())
    db = AsyncMock()
    db.get = AsyncMock(return_value=owned)

    with pytest.raises(VatReturnNotFoundError):
        await VatService._get_return(db, return_id, None)

    assert await VatService._get_return(db, return_id, owned.entity_id) is owned


def test_a_deployment_with_no_companies_keeps_the_legacy_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No company rows at all is the legacy deployment, not the M29 leak."""
    _install_db([])
    listed = AsyncMock(return_value=([], 0))
    monkeypatch.setattr(VatService, "list_periods", listed)
    try:
        response = TestClient(app).get("/api/v1/vat/periods")
    finally:
        _clear_db()

    assert response.status_code == 200
    assert listed.await_args.kwargs["entity_id"] is None


def test_an_explicit_unknown_entity_is_refused_on_every_vat_read() -> None:
    """M29 — an explicit id must name an ACTIVE company before any read."""
    known = _entity("alpha")
    unknown = uuid.uuid4()
    _install_db([known])
    listed = AsyncMock(return_value=([], 0))
    returned = AsyncMock(return_value=None)
    audited = AsyncMock(return_value=None)
    adjusted = AsyncMock(return_value=None)
    return_id = uuid.uuid4()
    try:
        with (
            patch.object(VatService, "list_periods", listed),
            patch.object(VatService, "get_return", returned),
            patch.object(VatService, "get_audit_trail", audited),
            patch.object(VatService, "add_adjustment", adjusted),
        ):
            client = TestClient(app)
            responses = [
                client.get(f"/api/v1/vat/periods?entity_id={unknown}"),
                client.get(f"/api/v1/vat/returns/{return_id}?entity_id={unknown}"),
                client.get(
                    f"/api/v1/vat/returns/{return_id}/audit?entity_id={unknown}"
                ),
                client.post(
                    f"/api/v1/vat/returns/{return_id}/adjustment?entity_id={unknown}",
                    json={"box_number": 4, "amount": 100, "reason": "fuel scale"},
                ),
            ]
    finally:
        _clear_db()

    for response in responses:
        assert response.status_code == 404, response.text
        assert "not found" in response.json()["detail"]
    listed.assert_not_awaited()
    returned.assert_not_awaited()
    audited.assert_not_awaited()
    adjusted.assert_not_awaited()


def test_an_explicit_inactive_entity_is_refused() -> None:
    """An inactive company answers like an unknown one (404), not with data."""
    inactive = _entity("gone", active=False)
    _install_db([inactive])
    listed = AsyncMock(return_value=([], 0))
    with patch.object(VatService, "list_periods", listed):
        try:
            response = TestClient(app).get(
                f"/api/v1/vat/periods?entity_id={inactive.id}"
            )
        finally:
            _clear_db()

    assert response.status_code == 404, response.text
    listed.assert_not_awaited()


def test_an_explicit_active_entity_is_still_used() -> None:
    active = _entity("alpha")
    _install_db([active])
    listed = AsyncMock(return_value=([], 0))
    with patch.object(VatService, "list_periods", listed):
        try:
            response = TestClient(app).get(
                f"/api/v1/vat/periods?entity_id={active.id}"
            )
        finally:
            _clear_db()

    assert response.status_code == 200
    assert listed.await_args.kwargs["entity_id"] == active.id


# ---------------------------------------------------------------------------
# The chat/MCP tools pass the same resolved scope
# ---------------------------------------------------------------------------


def _tool_response() -> SimpleNamespace:
    return SimpleNamespace(model_dump=lambda: {"ok": True})


@pytest.mark.asyncio
async def test_vat_tools_pass_the_resolved_company(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = _entity("alpha")
    db = _Session(entities=[a])
    period_id, return_id = uuid.uuid4(), uuid.uuid4()
    response = _tool_response()

    calculate = AsyncMock(return_value=response)
    get_return = AsyncMock(return_value=response)
    for_period = AsyncMock(return_value=response)
    adjustment = AsyncMock(return_value=response)
    audit = AsyncMock(return_value=response)
    monkeypatch.setattr(VatService, "calculate_return", calculate)
    monkeypatch.setattr(VatService, "get_return", get_return)
    monkeypatch.setattr(VatService, "get_return_for_period", for_period)
    monkeypatch.setattr(VatService, "add_adjustment", adjustment)
    monkeypatch.setattr(VatService, "get_audit_trail", audit)

    user_id = uuid.uuid4()
    assert (
        await ToolExecutor.execute(
            db,
            "vat.preview_return",
            {"vat_period_id": str(period_id)},
            user_id=user_id,
            user_role="accountant",
        )
    )["success"] is True
    assert calculate.await_args.kwargs["entity_id"] == a.id

    assert (
        await ToolExecutor.execute(
            db,
            "vat.transaction_detail",
            {"vat_return_id": str(return_id)},
            user_id=user_id,
            user_role="accountant",
        )
    )["success"] is True
    assert get_return.await_args.kwargs["entity_id"] == a.id

    assert (
        await ToolExecutor.execute(
            db,
            "vat.adjustment",
            {
                "vat_return_id": str(return_id),
                "box_number": 4,
                "amount": 100,
                "reason": "fuel scale",
            },
            user_id=user_id,
            user_role="accountant",
        )
    )["success"] is True
    assert adjustment.await_args.kwargs["entity_id"] == a.id

    assert (
        await ToolExecutor.execute(
            db,
            "vat.audit_trail",
            {"vat_return_id": str(return_id)},
            user_id=user_id,
            user_role="accountant",
        )
    )["success"] is True
    assert audit.await_args.kwargs["entity_id"] == a.id


@pytest.mark.asyncio
async def test_a_vat_tool_refuses_an_ambiguous_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two active companies and no explicit scope: refuse, do not pick one."""
    db = _Session(entities=[_entity("alpha"), _entity("beta")])
    calculate = AsyncMock(return_value=_tool_response())
    monkeypatch.setattr(VatService, "calculate_return", calculate)

    result = await ToolExecutor.execute(
        db,
        "vat.preview_return",
        {"vat_period_id": str(uuid.uuid4())},
        user_id=uuid.uuid4(),
        user_role="accountant",
    )

    assert result["success"] is False
    assert "Multiple active entities" in result["error"]
    calculate.assert_not_awaited()


# ---------------------------------------------------------------------------
# Kolega VAT-2 — entity resolution fails CLOSED
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_vat_scope_fails_closed_when_the_store_cannot_answer() -> None:
    """`I could not check` is not `there are no companies` (VAT-2).

    The probe used to swallow every exception and answer None — the legacy
    scope — so a database outage turned a scoped read/write into an
    unscoped one. It must answer 503 instead.
    """
    db = AsyncMock()
    db.execute = AsyncMock(side_effect=RuntimeError("store unavailable"))

    with pytest.raises(VatServiceError) as exc_info:
        await resolve_vat_scope(db, None)

    assert exc_info.value.status_code == 503


def test_the_vat_routes_fail_closed_when_the_scope_probe_errors() -> None:
    """The HTTP door answers 503, never an unscoped book."""

    class _BrokenDb:
        async def execute(self, *args, **kwargs):
            raise RuntimeError("store unavailable")

    async def _fake_get_db():
        yield _BrokenDb()

    app.dependency_overrides[get_db] = _fake_get_db
    try:
        response = TestClient(app).get("/api/v1/vat/periods")
    finally:
        _clear_db()

    assert response.status_code == 503, response.text


# ---------------------------------------------------------------------------
# Kolega VAT-4 — a filed return is HMRC's record; adjustments are refused
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_submitted_return_refuses_adjustments() -> None:
    """Amending a submitted return would make the book disagree with HMRC."""
    from src.validators.vat import VatAdjustmentCreate

    period = _period(None)
    vat_return = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        period=period,
        entity_id=None,
        submission_id="SUB-2026-0001",
        created_at=NOW,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=vat_return)
    db.commit = AsyncMock()

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.add_adjustment(
            db,
            vat_return.id,
            VatAdjustmentCreate(box_number=4, amount=100, reason="late invoice"),
            entity_id=None,
        )

    assert exc_info.value.status_code == 409
    assert "submitted" in exc_info.value.message
    db.commit.assert_not_awaited()


# ---------------------------------------------------------------------------
# Kolega VAT-3 — the ON DELETE SET NULL re-parenting is refused at load time
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_return_detached_from_its_periods_company_is_refused() -> None:
    """A SET NULL on one FK must not re-parent the row relative to its period.

    `vat_returns.entity_id` is denormalised from `vat_periods.entity_id`; if
    the return is unattributed while its period names a company, the row was
    detached underneath it and is refused (409), never served or amended.
    """
    a = _entity("alpha")
    period = _period(a.id)
    vat_return = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        period=period,
        entity_id=None,
        created_at=NOW,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=vat_return)

    with pytest.raises(VatServiceError) as exc_info:
        await VatService._get_return(db, vat_return.id, None)

    assert exc_info.value.status_code == 409
    assert "scope mismatch" in exc_info.value.message


# ---------------------------------------------------------------------------
# Kolega MTD-1 — a shared HMRC VRN does not share the book
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mtd_refuses_to_file_another_companys_return() -> None:
    """Company A's caller cannot file company B's return under the shared VRN."""
    from src.services.mtd_service import MtdService
    from src.services.mtd_service import (
        VatReturnNotFoundError as MtdVatReturnNotFoundError,
    )

    a, b = _entity("alpha"), _entity("beta")
    period = _period(b.id)
    vat_return = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        period=period,
        entity_id=b.id,
        created_at=NOW,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=vat_return)

    with patch.object(
        MtdService, "_get_access_token", new_callable=AsyncMock
    ) as token:
        with pytest.raises(MtdVatReturnNotFoundError):
            await MtdService.submit_vat_return(db, vat_return.id, entity_id=a.id)

    token.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_duplicate_submission_check_takes_a_row_lock() -> None:
    """Two concurrent filings must not both pass the already-submitted check."""
    from src.services.mtd_service import MtdService
    from src.services.mtd_service import (
        VatReturnAlreadySubmittedError as MtdAlreadySubmitted,
    )

    period = _period(None)
    vat_return = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        period=period,
        entity_id=None,
        submission_id="SUB-2026-0001",
        created_at=NOW,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=vat_return)

    with pytest.raises(MtdAlreadySubmitted):
        await MtdService.submit_vat_return(db, vat_return.id, entity_id=None)

    assert db.get.await_args.kwargs["with_for_update"] is True


def test_the_vrn_is_validated_and_quoted() -> None:
    """The VRN becomes a URL path segment: only the registered shapes pass."""
    from src.services.mtd_service import (
        MtdValidationError,
        _url_vrn,
        normalise_vrn,
    )

    assert normalise_vrn("GB 123 456 789") == "123456789"
    assert normalise_vrn("gb123456789") == "123456789"
    assert normalise_vrn("123456789012") == "123456789012"
    assert _url_vrn("GB123456789") == "123456789"

    for unsafe in ("12345", "GB12", "123456789/../../returns", "12345678a"):
        with pytest.raises(MtdValidationError):
            normalise_vrn(unsafe)


def test_the_submission_rate_limiter_bounds_a_burst() -> None:
    """A second filing inside the window is a 429, not a second HMRC call."""
    from src.services.mtd_service import (
        MtdRateLimitedError,
        MtdSubmissionRateLimiter,
    )

    MtdSubmissionRateLimiter.reset()
    try:
        MtdSubmissionRateLimiter.acquire("user:1:legacy", now=0.0)
        with pytest.raises(MtdRateLimitedError) as exc_info:
            MtdSubmissionRateLimiter.acquire("user:1:legacy", now=1.0)
        assert exc_info.value.status_code == 429
        assert exc_info.value.retry_after_seconds >= 1
        # After the window the operator may file again.
        MtdSubmissionRateLimiter.acquire(
            "user:1:legacy",
            now=MtdSubmissionRateLimiter.MIN_INTERVAL_SECONDS + 1,
        )
    finally:
        MtdSubmissionRateLimiter.reset()


def test_the_submit_route_rate_limits_a_second_filing() -> None:
    """The HTTP submission door answers 429 inside the window (MTD-1)."""
    from types import SimpleNamespace

    from src.middleware.auth import get_current_user
    from src.services.mtd_service import MtdSubmissionRateLimiter
    from src.validators.mtd import SubmitResponse

    entity = _entity("alpha")
    entity.jurisdiction = "GB"
    user = SimpleNamespace(id=uuid.uuid4(), role="accountant", is_active=True)
    return_id = uuid.uuid4()
    accepted = SubmitResponse(
        vat_return_id=return_id,
        submission_id="BANK",
        correlation_id="corr-1",
        status="accepted",
        processing_date=datetime(2026, 6, 27, tzinfo=timezone.utc),
    )

    class _Db:
        async def execute(self, *args, **kwargs):
            return _Result([entity])

    async def _fake_get_db():
        yield _Db()

    app.dependency_overrides[get_db] = _fake_get_db
    app.dependency_overrides[get_current_user] = lambda: user
    MtdSubmissionRateLimiter.reset()
    try:
        with patch(
            "src.routes.mtd.MtdService.submit_vat_return",
            new_callable=AsyncMock,
            return_value=accepted,
        ) as submit:
            http = TestClient(app)
            first = http.post(f"/api/v1/mtd/submit/{return_id}")
            second = http.post(f"/api/v1/mtd/submit/{return_id}")
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        MtdSubmissionRateLimiter.reset()

    assert first.status_code == 200, first.text
    assert second.status_code == 429, second.text
    assert "Retry-After" in second.headers
    assert submit.await_count == 1


# ---------------------------------------------------------------------------
# A filed return is HMRC's record — recalculation must not overwrite it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_filed_return_refuses_recalculation() -> None:
    """``submission_id`` stays set while the boxes were rewritten in place.

    The recalculation amended the return row without reopening it, so the
    local 9-box figures silently diverged from what HMRC holds. A filed
    return (submission_id / submitted_at) must refuse the amendment.
    """
    period = _period(None)
    filed = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        entity_id=None,
        box1=123,
        box2=0,
        box3=123,
        box4=0,
        box5=123,
        box6=0,
        box7=0,
        box8=0,
        box9=0,
        submission_id="SUB-2026-0001",
        submitted_at=NOW,
        created_at=NOW,
    )
    period.returns = [filed]
    db = _Session(transactions=[_journal(uuid.uuid4(), None)], period=period)

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.calculate_return(db, period.id)

    assert exc_info.value.status_code == 409
    assert "filed" in exc_info.value.message
    assert filed.box1 == 123, "the filed boxes were overwritten"
    assert db.commits == 0


def test_the_calculate_route_maps_a_filed_return_refusal_to_409() -> None:
    """The refusal is a typed 409, not an unhandled 500 from the base class."""
    entity = _entity("alpha")
    _install_db([entity])
    try:
        with patch.object(
            VatService,
            "calculate_return",
            new_callable=AsyncMock,
            side_effect=VatServiceError("filed with HMRC", status_code=409),
        ):
            response = TestClient(app).post(
                f"/api/v1/vat/periods/{uuid.uuid4()}/calculate"
            )
    finally:
        _clear_db()

    assert response.status_code == 409, response.text


# ---------------------------------------------------------------------------
# A return's company must still match its period's on the READ paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_return_refuses_a_return_detached_from_its_periods_company() -> None:
    """VAT-3's guard covered ``_get_return``; the plain read skipped it."""
    a = _entity("alpha")
    period = _period(a.id)
    vat_return = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        period=period,
        entity_id=None,
        created_at=NOW,
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=vat_return)

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.get_return(db, vat_return.id, entity_id=None)

    assert exc_info.value.status_code == 409
    assert "scope mismatch" in exc_info.value.message


class _FirstRow:
    def __init__(self, value) -> None:
        self._value = value

    def scalars(self):
        return self

    def first(self):
        return self._value


@pytest.mark.asyncio
async def test_get_return_for_period_refuses_a_detached_return() -> None:
    a = _entity("alpha")
    period = _period(a.id)
    vat_return = VatReturn(
        id=uuid.uuid4(),
        period_id=period.id,
        period=period,
        entity_id=None,
        created_at=NOW,
    )
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_FirstRow(vat_return))

    with pytest.raises(VatServiceError) as exc_info:
        await VatService.get_return_for_period(
            db, period.id, entity_id=None
        )

    assert exc_info.value.status_code == 409
    assert "scope mismatch" in exc_info.value.message


# ---------------------------------------------------------------------------
# MTD scope resolution fails CLOSED on a database error (no legacy None)
# ---------------------------------------------------------------------------


def test_mtd_scope_fails_closed_on_a_database_error() -> None:
    """`ProgrammingError`/`OperationalError` used to mean "legacy global".

    A database error is "I could not check", not "there are no companies":
    the route must refuse (503) and never call HMRC.
    """
    from sqlalchemy.exc import OperationalError

    class _BrokenDb:
        async def execute(self, *args, **kwargs):
            raise OperationalError("select 1", {}, Exception("store down"))

    async def _fake_get_db():
        yield _BrokenDb()

    app.dependency_overrides[get_db] = _fake_get_db
    try:
        with patch(
            "src.routes.mtd.MtdService.get_obligations",
            new_callable=AsyncMock,
        ) as obligations:
            response = TestClient(app).get("/api/v1/mtd/obligations")
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 503, response.text
    obligations.assert_not_awaited()


# ---------------------------------------------------------------------------
# A refused filing must not consume the submission window
# ---------------------------------------------------------------------------


def _gb_entity():
    entity = _entity("alpha")
    entity.jurisdiction = "GB"
    return entity


def _mtd_client(db) -> TestClient:
    from src.middleware.auth import get_current_user

    # One operator across both requests: the limiter is keyed by user id, so
    # a fresh id per request would hide the behaviour under test.
    user_id = uuid.uuid4()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=user_id, role="accountant", is_active=True
    )
    return TestClient(app)


def test_a_foreign_return_does_not_consume_the_submission_window() -> None:
    """A 404 is not a filing: the next real submit must not be a 429."""
    from src.services.mtd_service import (
        MtdSubmissionRateLimiter,
        VatReturnNotFoundError as MtdVatReturnNotFound,
    )
    from src.validators.mtd import SubmitResponse

    entity = _gb_entity()
    return_id = uuid.uuid4()
    accepted = SubmitResponse(
        vat_return_id=return_id,
        submission_id="BANK",
        correlation_id="corr-1",
        status="accepted",
        processing_date=datetime(2026, 6, 27, tzinfo=timezone.utc),
    )

    class _Db:
        async def execute(self, *args, **kwargs):
            return _Result([entity])

    MtdSubmissionRateLimiter.reset()
    try:
        client = _mtd_client(_Db())
        with patch(
            "src.routes.mtd.MtdService.submit_vat_return",
            new_callable=AsyncMock,
            side_effect=[
                MtdVatReturnNotFound(return_id),
                accepted,
            ],
        ) as submit:
            first = client.post(f"/api/v1/mtd/submit/{return_id}")
            second = client.post(f"/api/v1/mtd/submit/{return_id}")
    finally:
        app.dependency_overrides.pop(get_db, None)
        from src.middleware.auth import get_current_user

        app.dependency_overrides.pop(get_current_user, None)
        MtdSubmissionRateLimiter.reset()

    assert first.status_code == 404, first.text
    assert second.status_code == 200, second.text
    assert submit.await_count == 2


def test_a_duplicate_filing_does_not_consume_the_submission_window() -> None:
    """A 409 is not a filing either; the ownership check runs before HMRC."""
    from src.services.mtd_service import (
        MtdSubmissionRateLimiter,
        VatReturnAlreadySubmittedError,
    )
    from src.validators.mtd import SubmitResponse

    entity = _gb_entity()
    return_id = uuid.uuid4()
    accepted = SubmitResponse(
        vat_return_id=return_id,
        submission_id="BANK",
        correlation_id="corr-1",
        status="accepted",
        processing_date=datetime(2026, 6, 27, tzinfo=timezone.utc),
    )

    class _Db:
        async def execute(self, *args, **kwargs):
            return _Result([entity])

    MtdSubmissionRateLimiter.reset()
    try:
        client = _mtd_client(_Db())
        with patch(
            "src.routes.mtd.MtdService.submit_vat_return",
            new_callable=AsyncMock,
            side_effect=[
                VatReturnAlreadySubmittedError(return_id),
                accepted,
            ],
        ) as submit:
            first = client.post(f"/api/v1/mtd/submit/{return_id}")
            second = client.post(f"/api/v1/mtd/submit/{return_id}")
    finally:
        app.dependency_overrides.pop(get_db, None)
        from src.middleware.auth import get_current_user

        app.dependency_overrides.pop(get_current_user, None)
        MtdSubmissionRateLimiter.reset()

    assert first.status_code == 409, first.text
    assert second.status_code == 200, second.text
    assert submit.await_count == 2
