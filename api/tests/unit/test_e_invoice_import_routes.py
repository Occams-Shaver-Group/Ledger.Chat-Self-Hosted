"""F64-2b — the import endpoint: a draft is created, a refusal creates nothing."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.services.e_invoice_import import (
    EInvoiceImportService,
    ImportArithmeticError,
    ImportDuplicateError,
    ImportSupplierUnknownError,
)

UPLOAD = {"file": ("inv.xml", b"<Invoice/>", "application/xml")}


def _client() -> AsyncClient:
    app.dependency_overrides[get_db] = lambda: object()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _clear() -> None:
    app.dependency_overrides.pop(get_db, None)


def _result() -> dict:
    return {
        "status": "draft",
        "transaction_id": str(uuid.uuid4()),
        "document_id": str(uuid.uuid4()),
        "supplier": {"id": str(uuid.uuid4()), "name": "Contoso Supplies", "created": False},
        "reference": "SUP-2026-0042",
        "issue_date": "2026-03-01",
        "currency": "GBP",
        "totals": {"line_total": 100_000, "tax_total": 20_000, "grand_total": 120_000},
        "line_count": 1,
        "vat_groups": [{"rate_bp": 2000, "base": 100_000, "tax": 20_000}],
    }


@pytest.mark.asyncio
async def test_a_valid_document_is_drafted_and_201_returned() -> None:
    with patch.object(
        EInvoiceImportService,
        "import_document",
        new_callable=AsyncMock,
        return_value=_result(),
    ) as importer:
        async with _client() as client:
            try:
                response = await client.post(
                    "/api/v1/invoices/import-e-invoice",
                    files=UPLOAD,
                    data={"expense_account_code": "5000"},
                )
            finally:
                _clear()

    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "draft"
    assert body["supplier"]["name"] == "Contoso Supplies"
    assert importer.await_args.kwargs["expense_account_code"] == "5000"
    assert importer.await_args.kwargs["create_supplier"] is False


@pytest.mark.asyncio
async def test_the_expense_account_is_required() -> None:
    async with _client() as client:
        try:
            response = await client.post(
                "/api/v1/invoices/import-e-invoice", files=UPLOAD
            )
        finally:
            _clear()

    assert response.status_code == 422  # the form field is missing


@pytest.mark.asyncio
async def test_an_arithmetic_failure_returns_the_violations() -> None:
    violations = [
        {"rule": "BR-CO-10", "bt": "BT-106", "message": "line sum mismatch"}
    ]
    with patch.object(
        EInvoiceImportService,
        "import_document",
        new_callable=AsyncMock,
        side_effect=ImportArithmeticError("does not add up", violations=violations),
    ):
        async with _client() as client:
            try:
                response = await client.post(
                    "/api/v1/invoices/import-e-invoice",
                    files=UPLOAD,
                    data={"expense_account_code": "5000"},
                )
            finally:
                _clear()

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == detail["code"] == "e_invoice_import_arithmetic"
    assert detail["violations"] == violations


@pytest.mark.asyncio
async def test_a_duplicate_is_409() -> None:
    with patch.object(
        EInvoiceImportService,
        "import_document",
        new_callable=AsyncMock,
        side_effect=ImportDuplicateError("already recorded as transaction X"),
    ):
        async with _client() as client:
            try:
                response = await client.post(
                    "/api/v1/invoices/import-e-invoice",
                    files=UPLOAD,
                    data={"expense_account_code": "5000"},
                )
            finally:
                _clear()

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "e_invoice_import_duplicate"


@pytest.mark.asyncio
async def test_an_unknown_supplier_returns_its_candidates() -> None:
    with patch.object(
        EInvoiceImportService,
        "import_document",
        new_callable=AsyncMock,
        side_effect=ImportSupplierUnknownError("Contoso Supplies", ["Contoso Supply Ltd"]),
    ):
        async with _client() as client:
            try:
                response = await client.post(
                    "/api/v1/invoices/import-e-invoice",
                    files=UPLOAD,
                    data={"expense_account_code": "5000"},
                )
            finally:
                _clear()

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["candidates"] == ["Contoso Supply Ltd"]
