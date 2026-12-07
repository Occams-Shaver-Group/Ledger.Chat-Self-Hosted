"""Regression tests for the shared entity-scope dependency (F19/F20).

The route-level tests prove wiring: a resolved scope reaches the service and
an ambiguous/unknown scope stops the request before any service call.  The
resolver tests prove the 409/404 semantics without a database.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from src.index import app
from src.routes._entity_scope import (
    entity_scope,
    header_entity_id,
    resolve_scope,
)
from src.services.entity_service import AmbiguousEntityError

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()


def _entity(entity_id: uuid.UUID, *, active: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=entity_id, is_active=active, ledger_name="main")


def _db_with_one_entity_row(entity_id: uuid.UUID) -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = entity_id
    db.execute.return_value = result
    return db


# ---------------------------------------------------------------------------
# Resolver semantics
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_omitted_scope_resolves_the_single_active_entity() -> None:
    db = AsyncMock()
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=_entity(ENTITY_A),
    ):
        assert await resolve_scope(db, None) == ENTITY_A


@pytest.mark.asyncio
async def test_omitted_scope_with_several_active_entities_is_409() -> None:
    db = AsyncMock()
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        side_effect=AmbiguousEntityError([ENTITY_A, ENTITY_B]),
    ):
        with pytest.raises(HTTPException) as exc:
            await resolve_scope(db, None)
    assert exc.value.status_code == 409
    assert exc.value.detail["type"] == "ambiguous_entity"


@pytest.mark.asyncio
async def test_omitted_scope_with_no_active_but_existing_rows_is_409() -> None:
    db = _db_with_one_entity_row(ENTITY_A)
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=None,
    ):
        with pytest.raises(HTTPException) as exc:
            await resolve_scope(db, None)
    assert exc.value.status_code == 409
    assert exc.value.detail["type"] == "no_active_entity"


@pytest.mark.asyncio
async def test_legacy_deployment_with_no_company_rows_keeps_none() -> None:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=None,
    ):
        assert await resolve_scope(db, None) is None


@pytest.mark.asyncio
async def test_explicit_active_entity_is_returned() -> None:
    db = AsyncMock()
    with patch(
        "src.services.entity_service.EntityService.get_entity",
        new_callable=AsyncMock,
        return_value=_entity(ENTITY_A),
    ):
        assert await resolve_scope(db, ENTITY_A) == ENTITY_A


@pytest.mark.asyncio
async def test_explicit_unknown_entity_is_404() -> None:
    db = AsyncMock()
    with patch(
        "src.services.entity_service.EntityService.get_entity",
        new_callable=AsyncMock,
        return_value=None,
    ):
        with pytest.raises(HTTPException) as exc:
            await resolve_scope(db, ENTITY_A)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_explicit_inactive_entity_is_404() -> None:
    db = AsyncMock()
    with patch(
        "src.services.entity_service.EntityService.get_entity",
        new_callable=AsyncMock,
        return_value=_entity(ENTITY_A, active=False),
    ):
        with pytest.raises(HTTPException) as exc:
            await resolve_scope(db, ENTITY_A)
    assert exc.value.status_code == 404


def test_header_entity_id_parses_a_uuid() -> None:
    request = SimpleNamespace(headers={"x-entity-id": f"  {ENTITY_A}  "})
    assert header_entity_id(request) == ENTITY_A


def test_header_entity_id_refuses_a_malformed_value() -> None:
    request = SimpleNamespace(headers={"x-entity-id": "not-a-uuid"})
    with pytest.raises(HTTPException) as exc:
        header_entity_id(request)
    assert exc.value.status_code == 422


# ---------------------------------------------------------------------------
# Route wiring: each resolved scope reaches its service
# ---------------------------------------------------------------------------


def _override_scope(value: uuid.UUID | None):
    app.dependency_overrides[entity_scope] = lambda: value


def _clear_scope_override() -> None:
    app.dependency_overrides.pop(entity_scope, None)


def test_bank_list_passes_the_resolved_scope() -> None:
    client = TestClient(app)
    _override_scope(ENTITY_A)
    try:
        with patch(
            "src.routes.bank.BankService.list_accounts",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_list:
            response = client.get("/api/v1/bank/accounts")
    finally:
        _clear_scope_override()
    assert response.status_code == 200
    assert mock_list.await_args.kwargs["entity_id"] == ENTITY_A


def test_bank_get_passes_the_resolved_scope() -> None:
    client = TestClient(app)
    _override_scope(ENTITY_A)
    try:
        with patch(
            "src.routes.bank.BankService.get_account",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_get:
            response = client.get(f"/api/v1/bank/accounts/{uuid.uuid4()}")
    finally:
        _clear_scope_override()
    assert response.status_code == 404
    assert mock_get.await_args.kwargs["entity_id"] == ENTITY_A


def test_coa_list_passes_the_resolved_scope() -> None:
    client = TestClient(app)
    _override_scope(ENTITY_A)
    try:
        with patch(
            "src.routes.coa.CoaService.list_accounts",
            new_callable=AsyncMock,
            return_value=[],
        ) as mock_list:
            response = client.get("/api/v1/coa/")
    finally:
        _clear_scope_override()
    assert response.status_code == 200
    assert mock_list.await_args.kwargs["entity_id"] == ENTITY_A


def test_coa_get_passes_the_resolved_scope() -> None:
    client = TestClient(app)
    _override_scope(ENTITY_A)
    try:
        with patch(
            "src.routes.coa.CoaService.get_account",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_get:
            response = client.get(f"/api/v1/coa/{uuid.uuid4()}")
    finally:
        _clear_scope_override()
    assert response.status_code == 404
    assert mock_get.await_args.kwargs["entity_id"] == ENTITY_A


def test_recurring_list_passes_the_resolved_scope() -> None:
    client = TestClient(app)
    _override_scope(ENTITY_A)
    try:
        with patch(
            "src.routes.recurring.RecurringService.list_templates",
            new_callable=AsyncMock,
            return_value=([], 0),
        ) as mock_list:
            response = client.get("/api/v1/recurring/templates")
    finally:
        _clear_scope_override()
    assert response.status_code == 200
    assert mock_list.await_args.kwargs["entity_id"] == ENTITY_A


def test_ambiguous_scope_stops_the_request_before_the_service() -> None:
    client = TestClient(app)
    app.dependency_overrides[entity_scope] = lambda: (_ for _ in ()).throw(
        HTTPException(
            status_code=409,
            detail={"type": "ambiguous_entity", "message": "pick a company"},
        )
    )
    try:
        with patch(
            "src.routes.coa.CoaService.list_accounts",
            new_callable=AsyncMock,
        ) as mock_list:
            response = client.get("/api/v1/coa/")
    finally:
        _clear_scope_override()
    assert response.status_code == 409
    mock_list.assert_not_awaited()


def test_unknown_scope_stops_the_request_before_the_service() -> None:
    client = TestClient(app)
    app.dependency_overrides[entity_scope] = lambda: (_ for _ in ()).throw(
        HTTPException(
            status_code=404,
            detail={"type": "entity_not_found", "message": "no such company"},
        )
    )
    try:
        with patch(
            "src.routes.bank.BankService.list_accounts",
            new_callable=AsyncMock,
        ) as mock_list:
            response = client.get("/api/v1/bank/accounts")
    finally:
        _clear_scope_override()
    assert response.status_code == 404
    mock_list.assert_not_awaited()
