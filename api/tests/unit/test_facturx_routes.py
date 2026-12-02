"""F64-2c — the hybrid Factur-X endpoint: media type, headers, refusals."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.middleware.auth import get_current_user
from src.services.factur_x import FacturXService
from src.services.invoice_service import InvoiceNotFoundError, InvoiceServiceError

INVOICE_ID = uuid.uuid4()
PAYLOAD = b"%PDF-1.7\nhybrid\n"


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
async def test_the_hybrid_is_returned_as_a_pdf_with_its_headers(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        FacturXService,
        "build",
        AsyncMock(return_value=(PAYLOAD, SimpleNamespace(number="INV-2026-0001"))),
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/factur-x"
            )
    finally:
        _clear()

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/pdf"
    assert response.content == PAYLOAD
    assert response.headers["x-facturx-conformance"] == "EN 16931"
    assert response.headers["x-facturx-embedded"] == "factur-x.xml"
    assert "INV-2026-0001-factur-x.pdf" in response.headers[
        "content-disposition"
    ]


@pytest.mark.asyncio
async def test_an_unarchived_source_is_a_named_409(monkeypatch) -> None:
    monkeypatch.setattr(
        FacturXService,
        "build",
        AsyncMock(
            side_effect=InvoiceServiceError(
                "no archived copy",
                status_code=409,
                error_type="invoice_pdf_not_archived",
            )
        ),
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/factur-x"
            )
    finally:
        _clear()

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "invoice_pdf_not_archived"


@pytest.mark.asyncio
async def test_an_unreadable_source_pdf_is_a_named_422(monkeypatch) -> None:
    monkeypatch.setattr(
        FacturXService,
        "build",
        AsyncMock(
            side_effect=InvoiceServiceError(
                "not a pdf",
                status_code=422,
                error_type="facturx_source_pdf_invalid",
            )
        ),
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/factur-x"
            )
    finally:
        _clear()

    assert response.status_code == 422
    assert response.json()["detail"]["type"] == "facturx_source_pdf_invalid"


@pytest.mark.asyncio
async def test_a_missing_invoice_is_a_404(monkeypatch) -> None:
    monkeypatch.setattr(
        FacturXService,
        "build",
        AsyncMock(side_effect=InvoiceNotFoundError(str(INVOICE_ID))),
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/factur-x"
            )
    finally:
        _clear()

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_non_ascii_reference_yields_an_ascii_filename(monkeypatch) -> None:
    monkeypatch.setattr(
        FacturXService,
        "build",
        AsyncMock(
            return_value=(PAYLOAD, SimpleNamespace(number="INV-\u65e5\u672c\u8a9e-1"))
        ),
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/factur-x"
            )
    finally:
        _clear()

    assert response.status_code == 200
    header = response.headers["content-disposition"]
    header.encode("ascii")  # must be a header a client can read
    assert "INV--1-factur-x.pdf" in header


@pytest.mark.asyncio
async def test_a_dry_run_returns_the_official_and_pdf_reports(
    monkeypatch,
) -> None:
    from src.services.einvoice_validation import EInvoiceValidationService, OfficialValidation

    monkeypatch.setattr(
        FacturXService,
        "build",
        AsyncMock(return_value=(PAYLOAD, SimpleNamespace(number="INV-2026-0001"))),
    )
    monkeypatch.setattr(
        EInvoiceValidationService,
        "validate",
        AsyncMock(
            return_value=OfficialValidation(
                status="pass",
                syntax="cii",
                profile="facturx",
                xsd={"status": "pass", "errors": []},
                schematron={"status": "pass", "violations": []},
            )
        ),
    )
    from src.services import factur_x as factur_x_module

    monkeypatch.setattr(
        factur_x_module,
        "audit",
        lambda payload: {
            "status": "structure-fail",
            "checks": {"output_intent": False},
            "conformance": "unverified",
        },
    )
    try:
        async with _client() as client:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/factur-x",
                params={"dry_run": "true"},
            )
    finally:
        _clear()

    assert response.status_code == 200
    body = response.json()
    assert body["official"]["status"] == "pass"
    assert body["pdf"]["status"] == "structure-fail"
    assert body["pdf"]["conformance"] == "unverified"
    # A dry run never archives: the build was asked not to store.
    assert FacturXService.build.await_args.kwargs["store"] is False
