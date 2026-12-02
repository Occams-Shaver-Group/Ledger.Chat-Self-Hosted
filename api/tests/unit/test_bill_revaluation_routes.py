"""F64-3c-2 — the bill revaluation endpoints: body, codes, and auth."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.services.bill_fx_revaluation import (
    BillFxRevaluationError,
    BillFxRevaluationService,
    BillRevaluationLine,
    BillRevaluationResult,
)
from src.services.invoice_service import InvoiceService, InvoiceServiceError

BILL_ID = uuid.uuid4()
ENTITY_ID = uuid.uuid4()

RESULT = BillRevaluationResult(
    period_end=date(2026, 3, 31),
    created=[
        BillRevaluationLine(
            bill_transaction_id=BILL_ID,
            reference="JE-2026-0001",
            currency="EUR",
            carrying_base=85000,
            revalued_base=90000,
            fx_difference=5000,
            revaluation_transaction_id=uuid.uuid4(),
            reversal_transaction_id=uuid.uuid4(),
        )
    ],
    skipped=[],
    totals={"EUR": 5000},
)


class _Result:
    def scalars(self):
        return self

    def all(self):
        return []


class _Db:
    async def execute(self, statement):  # noqa: ANN001
        return _Result()


def _client() -> AsyncClient:
    app.dependency_overrides[get_db] = lambda: _Db()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="owner"
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _clear() -> None:
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_post_returns_201_and_the_lines(monkeypatch) -> None:
    monkeypatch.setattr(
        BillFxRevaluationService,
        "run",
        AsyncMock(return_value=RESULT),
    )
    try:
        async with _client() as client:
            response = await client.post(
                "/api/v1/fx/bill-revaluations",
                json={"period_end": "2026-03-31", "rates": {"EUR": "0.90"}},
            )
    finally:
        _clear()

    assert response.status_code == 201
    body = response.json()
    assert body["totals"] == {"EUR": 5000}
    assert body["created"][0]["bill_transaction_id"] == str(BILL_ID)
    assert body["created"][0]["fx_difference"] == 5000


@pytest.mark.asyncio
async def test_a_refusal_names_its_code(monkeypatch) -> None:
    monkeypatch.setattr(
        BillFxRevaluationService,
        "run",
        AsyncMock(
            side_effect=BillFxRevaluationError(
                "no payable",
                status_code=422,
                error_type="bill_journal_malformed",
            )
        ),
    )
    try:
        async with _client() as client:
            response = await client.post(
                "/api/v1/fx/bill-revaluations",
                json={"period_end": "2026-03-31", "rates": {"EUR": "0.90"}},
            )
    finally:
        _clear()

    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "bill_journal_malformed"


@pytest.mark.asyncio
async def test_get_returns_an_empty_list(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService,
        "_entity_scope_for",
        AsyncMock(return_value=ENTITY_ID),
    )
    try:
        async with _client() as client:
            response = await client.get(
                "/api/v1/fx/bill-revaluations",
                params={"period_end": "2026-03-31"},
            )
    finally:
        _clear()

    assert response.status_code == 200
    assert response.json() == []


@pytest.mark.asyncio
async def test_an_ambiguous_scope_is_a_named_409(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService,
        "_entity_scope_for",
        AsyncMock(
            side_effect=InvoiceServiceError(
                "several active entities; name one",
                status_code=409,
                error_type="entity_scope_ambiguous",
            )
        ),
    )
    try:
        async with _client() as client:
            response = await client.get(
                "/api/v1/fx/bill-revaluations",
                params={"period_end": "2026-03-31"},
            )
    finally:
        _clear()

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "entity_scope_ambiguous"
