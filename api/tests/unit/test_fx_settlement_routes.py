"""F64-3b — the settlement endpoints: body, codes, and auth."""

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
from src.services.invoice_service import InvoiceNotFoundError, InvoiceService, InvoiceServiceError
from src.validators.invoice import (
    InvoiceSettle,
    InvoiceSettlementResponse,
    InvoiceSettlementsResponse,
)

INVOICE_ID = uuid.uuid4()

SETTLEMENT = InvoiceSettlementResponse(
    id=uuid.uuid4(),
    invoice_id=INVOICE_ID,
    transaction_id=uuid.uuid4(),
    amount_document=1200,
    amount_base=1050,
    ar_base=1020,
    fx_difference=30,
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
        InvoiceService,
        "settle_invoice",
        AsyncMock(return_value=SETTLEMENT),
    )
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/invoices/{INVOICE_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_document": 1200,
                    "amount_base": 1050,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 201
    body = response.json()
    assert body["ar_base"] == 1020
    assert body["fx_difference"] == 30
    assert body["transaction_id"] == str(SETTLEMENT.transaction_id)


@pytest.mark.asyncio
async def test_settle_refusals_keep_their_named_code(monkeypatch) -> None:
    async def refuse(db, invoice_id, data):
        raise InvoiceServiceError(
            "That settlement receipt already encodes a different amount.",
            status_code=409,
            error_type="invoice_settlement_conflict",
        )

    monkeypatch.setattr(InvoiceService, "settle_invoice", refuse)
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/invoices/{INVOICE_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_document": 1200,
                    "amount_base": 1050,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "invoice_settlement_conflict"


@pytest.mark.asyncio
async def test_settle_a_missing_invoice_is_404(monkeypatch) -> None:
    async def missing(db, invoice_id, data):
        raise InvoiceNotFoundError(str(invoice_id))

    monkeypatch.setattr(InvoiceService, "settle_invoice", missing)
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/invoices/{INVOICE_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_document": 1200,
                    "amount_base": 1050,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_settle_requires_authentication() -> None:
    app.dependency_overrides[get_db] = lambda: SimpleNamespace()
    # The suite's autouse fixture installs a fake owner; this test removes it
    # to exercise the real dependency (the fixture restores it at teardown).
    app.dependency_overrides.pop(get_current_user, None)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/v1/invoices/{INVOICE_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_document": 1200,
                    "amount_base": 1050,
                    "bank_account_code": "1010",
                },
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_get_settlement_404s_when_there_is_none(monkeypatch) -> None:
    monkeypatch.setattr(
        InvoiceService, "get_settlement", AsyncMock(return_value=None)
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/settlement"
            )
    finally:
        _clear()

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_settlements_returns_the_totals_and_every_row(monkeypatch) -> None:
    listing = InvoiceSettlementsResponse(
        invoice_id=INVOICE_ID,
        status="partially_paid",
        amount_document_settled=1200,
        amount_document_outstanding=600,
        amount_base_settled=1050,
        settlements=[SETTLEMENT],
    )
    monkeypatch.setattr(
        InvoiceService, "list_settlements", AsyncMock(return_value=listing)
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/settlements"
            )
    finally:
        _clear()

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "partially_paid"
    assert body["amount_document_settled"] == 1200
    assert body["amount_document_outstanding"] == 600
    assert body["settlements"][0]["amount_document"] == 1200


@pytest.mark.asyncio
async def test_settlements_on_a_missing_invoice_is_404(monkeypatch) -> None:
    async def missing(db, invoice_id):
        raise InvoiceNotFoundError(str(invoice_id))

    monkeypatch.setattr(InvoiceService, "list_settlements", missing)
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/settlements"
            )
    finally:
        _clear()

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_over_settlement_keeps_its_named_code(monkeypatch) -> None:
    async def refuse(db, invoice_id, data):
        raise InvoiceServiceError(
            "Invoice has 600 document minor units outstanding.",
            status_code=422,
            error_type="invoice_over_settled",
        )

    monkeypatch.setattr(InvoiceService, "settle_invoice", refuse)
    try:
        async with _client() as client:
            response = await client.post(
                f"/api/v1/invoices/{INVOICE_ID}/settle",
                json={
                    "settled_on": "2026-02-10",
                    "amount_document": 1200,
                    "amount_base": 1050,
                    "bank_account_code": "1010",
                },
            )
    finally:
        _clear()

    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "invoice_over_settled"


def test_the_document_portion_is_required_and_positive() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        InvoiceSettle(
            settled_on=date(2026, 2, 10),
            amount_base=1050,
            bank_account_code="1010",
        )
    with pytest.raises(ValidationError):
        InvoiceSettle(
            settled_on=date(2026, 2, 10),
            amount_document=0,
            amount_base=1050,
            bank_account_code="1010",
        )
