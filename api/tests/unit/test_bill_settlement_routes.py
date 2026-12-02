"""F64-3b-2 — the bill settlement endpoints: body, codes, and auth."""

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
from src.services.bill_settlement import (
    BillSettlementError,
    BillSettlementService,
)
from src.validators.transaction import BillSettlementResponse

BILL_ID = uuid.uuid4()

SETTLEMENT = BillSettlementResponse(
    id=uuid.uuid4(),
    bill_transaction_id=BILL_ID,
    payment_transaction_id=uuid.uuid4(),
    amount_base=82000,
    ap_base=85000,
    fx_difference=3000,
    settled_on=date(2026, 2, 10),
)


def _client() -> AsyncClient:
    app.dependency_overrides[get_db] = lambda: SimpleNamespace()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=uuid.uuid4(), role="owner"
    )
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _clear() -> None:
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_settle_returns_201_and_the_allocation(monkeypatch) -> None:
    monkeypatch.setattr(
        BillSettlementService,
        "settle_bill",
        AsyncMock(return_value=SETTLEMENT),
    )
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/bills/{BILL_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_base": 82000,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 201
    assert response.json()["bill_transaction_id"] == str(BILL_ID)
    assert response.json()["fx_difference"] == 3000


@pytest.mark.asyncio
async def test_a_refusal_names_its_code(monkeypatch) -> None:
    monkeypatch.setattr(
        BillSettlementService,
        "settle_bill",
        AsyncMock(
            side_effect=BillSettlementError(
                "not a bill",
                status_code=422,
                error_type="bill_not_a_bill",
            )
        ),
    )
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/bills/{BILL_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_base": 82000,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 422
    body = response.json()["detail"]
    assert (body["type"], body["code"]) == (
        "bill_not_a_bill",
        "bill_not_a_bill",
    )


@pytest.mark.asyncio
async def test_get_settlement_returns_404_when_none(monkeypatch) -> None:
    monkeypatch.setattr(
        BillSettlementService,
        "get_settlement",
        AsyncMock(return_value=None),
    )
    try:
        async with _client() as client:
            response = await client.get(f"/api/v1/bills/{BILL_ID}/settlement")
    finally:
        _clear()

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_negative_amount_is_refused_before_the_service(monkeypatch) -> None:
    settle = AsyncMock(return_value=SETTLEMENT)
    monkeypatch.setattr(BillSettlementService, "settle_bill", settle)
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/bills/{BILL_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_base": -1,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 422
    settle.assert_not_awaited()
