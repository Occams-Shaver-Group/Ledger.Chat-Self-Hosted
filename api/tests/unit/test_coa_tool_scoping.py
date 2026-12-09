"""COA tools write into the book the request resolved — never NULL.

``coa.add_account`` and ``coa.load_template`` used to call ``CoaService``
without an entity, so a deployment with one active company still created a
chart of accounts nobody owned (``entity_id IS NULL``). These tests pin the
tools to the same resolver the other money tools use: an explicit
``entity_id`` wins and must name an active company, exactly one active
company resolves, and a second active company is refused rather than
guessed.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from src.services import tool_executor as tools
from src.services.coa_service import CoaService
from src.services.tool_executor import ToolExecutorError

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()

API_REGISTRY = (
    Path(__file__).resolve().parents[2] / "src" / "skills" / "registry.yaml"
)
TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "src" / "coa_templates"

SHIPPED_TEMPLATES = {
    "eu_generic_ifrs",
    "micro_entity_simplified",
    "property_landlord_vat",
    "uk_limited_company_no_vat",
    "uk_limited_company_vat",
    "uk_partnership_no_vat",
    "uk_partnership_vat",
    "uk_sole_trader_no_vat",
    "uk_sole_trader_vat",
    "us_c_corp_accrual",
    "us_llc_accrual",
}


class _ScalarResult:
    """Enough of a SQLAlchemy Result for the entity resolvers."""

    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _EntitySession:
    """A session whose ``select(Entity)`` answers with one fixed list."""

    def __init__(self, entities) -> None:
        self.entities = list(entities)

    async def execute(self, statement):
        return _ScalarResult(self.entities)


def _entity(entity_id: uuid.UUID, *, active: bool = True):
    return SimpleNamespace(id=entity_id, is_active=active)


def _account(code: str = "5210"):
    return SimpleNamespace(
        model_dump=lambda: {
            "code": code,
            "name": "Marketing",
            "category": "Expense",
            "type": "Expense",
        }
    )


# ---------------------------------------------------------------------------
# The resolver the handlers now use
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_active_company_is_the_implicit_scope() -> None:
    db = _EntitySession([_entity(ENTITY_A)])

    assert await tools._scoped_entity(db) == ENTITY_A


@pytest.mark.asyncio
async def test_a_second_active_company_is_refused_not_guessed() -> None:
    db = _EntitySession([_entity(ENTITY_A), _entity(ENTITY_B)])

    with pytest.raises(ToolExecutorError) as raised:
        await tools._scoped_entity(db)

    assert "Multiple active entities" in str(raised.value)


@pytest.mark.asyncio
async def test_an_explicit_entity_wins_when_it_is_active() -> None:
    db = _EntitySession([_entity(ENTITY_A)])

    assert (
        await tools._scoped_entity(db, {"entity_id": str(ENTITY_A)})
        == ENTITY_A
    )


@pytest.mark.asyncio
async def test_an_explicit_entity_must_name_an_active_company() -> None:
    db = _EntitySession([_entity(ENTITY_B, active=False)])

    with pytest.raises(ToolExecutorError) as raised:
        await tools._scoped_entity(db, {"entity_id": str(ENTITY_B)})

    assert "not found" in str(raised.value).lower()


# ---------------------------------------------------------------------------
# The handlers stamp that scope on the account they create
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_add_account_uses_the_single_active_company() -> None:
    db = _EntitySession([_entity(ENTITY_A)])
    with patch.object(
        CoaService, "create_account", AsyncMock(return_value=_account())
    ) as create:
        await tools._coa_add_account(
            db,
            {
                "code": "5210",
                "name": "Marketing",
                "category": "Expense",
                "type": "Expense",
            },
        )

    assert create.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_add_account_forwards_the_resolved_scope() -> None:
    db = AsyncMock()
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ), patch.object(
        CoaService, "create_account", AsyncMock(return_value=_account())
    ) as create:
        await tools._coa_add_account(
            db,
            {
                "code": "5210",
                "name": "Marketing",
                "category": "Expense",
                "type": "Expense",
                "entity_id": str(ENTITY_A),
            },
        )

    assert create.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_add_account_refuses_two_active_companies_before_creating() -> None:
    db = _EntitySession([_entity(ENTITY_A), _entity(ENTITY_B)])

    with patch.object(
        CoaService, "create_account", AsyncMock()
    ) as create, pytest.raises(ToolExecutorError):
        await tools._coa_add_account(
            db,
            {
                "code": "5210",
                "name": "Marketing",
                "category": "Expense",
                "type": "Expense",
            },
        )

    create.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_account_refuses_no_active_company_before_creating() -> None:
    db = _EntitySession([])

    with patch.object(
        CoaService, "create_account", AsyncMock()
    ) as create, pytest.raises(ToolExecutorError) as raised:
        await tools._coa_add_account(
            db,
            {
                "code": "5210",
                "name": "Marketing",
                "category": "Expense",
                "type": "Expense",
            },
        )

    create.assert_not_awaited()
    assert "active company" in str(raised.value).lower()


@pytest.mark.asyncio
async def test_load_template_refuses_two_active_companies_before_loading() -> None:
    db = _EntitySession([_entity(ENTITY_A), _entity(ENTITY_B)])

    with patch.object(
        CoaService, "load_template", AsyncMock()
    ) as load, pytest.raises(ToolExecutorError):
        await tools._coa_load_template(
            db, {"template_name": "uk_limited_company_vat"}
        )

    load.assert_not_awaited()


@pytest.mark.asyncio
async def test_load_template_refuses_no_active_company_before_loading() -> None:
    db = _EntitySession([])

    with patch.object(
        CoaService, "load_template", AsyncMock()
    ) as load, pytest.raises(ToolExecutorError) as raised:
        await tools._coa_load_template(
            db, {"template_name": "uk_limited_company_vat"}
        )

    load.assert_not_awaited()
    assert "active company" in str(raised.value).lower()


@pytest.mark.asyncio
async def test_load_template_uses_the_single_active_company() -> None:
    db = _EntitySession([_entity(ENTITY_A)])
    accounts = [
        SimpleNamespace(code="1150", name="Clearing Account", category="Asset")
    ]
    with patch.object(
        CoaService, "load_template", AsyncMock(return_value=accounts)
    ) as load:
        await tools._coa_load_template(
            db, {"template_name": "uk_limited_company_vat"}
        )

    assert load.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_load_template_forwards_the_resolved_scope() -> None:
    db = AsyncMock()
    accounts = [
        SimpleNamespace(code="1150", name="Clearing Account", category="Asset"),
        SimpleNamespace(code="3200", name="Conversion Clearing", category="Equity"),
    ]
    with patch.object(
        tools, "_scoped_entity", AsyncMock(return_value=ENTITY_A)
    ), patch.object(
        CoaService, "load_template", AsyncMock(return_value=accounts)
    ) as load:
        result = await tools._coa_load_template(
            db,
            {"template_name": "uk_limited_company_vat", "entity_id": str(ENTITY_A)},
        )

    assert load.await_args.kwargs["entity_id"] == ENTITY_A
    assert result["loaded"] == 2
    assert {a["code"] for a in result["accounts"]} == {"1150", "3200"}


# ---------------------------------------------------------------------------
# Every shipped template carries the cutover's two accounts
# ---------------------------------------------------------------------------


def test_every_shipped_template_has_both_clearing_codes() -> None:
    files = sorted(TEMPLATES_DIR.glob("*.json"))
    assert {path.stem for path in files} == SHIPPED_TEMPLATES

    for path in files:
        accounts = json.loads(path.read_text())
        codes = [account["code"] for account in accounts]
        assert len(codes) == len(set(codes)), f"{path.name} has duplicate codes"
        by_code = {account["code"]: account for account in accounts}

        assert "1150" in by_code, f"{path.name} is missing 1150"
        assert by_code["1150"]["category"] == "Asset"
        assert by_code["1150"]["type"] == "CurrentAsset"
        assert "3200" in by_code, f"{path.name} is missing 3200"
        assert by_code["3200"]["category"] == "Equity"
        assert by_code["3200"]["type"] == "Equity"


def test_the_load_template_description_lists_all_eleven_templates() -> None:
    tools_by_id = {
        tool["id"]: tool
        for tool in (yaml.safe_load(API_REGISTRY.read_text()) or [])
    }
    description = tools_by_id["coa.load_template"]["description"]

    for stem in SHIPPED_TEMPLATES:
        assert stem in description, f"{stem} missing from the description"
    assert "11" in description
