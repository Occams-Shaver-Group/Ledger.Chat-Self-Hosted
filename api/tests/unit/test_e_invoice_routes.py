"""F64-2a — the e-invoice endpoints: XML, dry-run JSON, refusals, archive."""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree as ET

import pytest
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.services.e_invoice import (
    EInvoiceInvalidError,
    EInvoiceNotIssuedError,
    EInvoiceService,
)

INVOICE_ID = uuid.uuid4()


def _document(profile="en16931"):
    from src.services.e_invoice import EInvoice, Line, Party, TaxSubtotal

    return EInvoice(
        profile=profile,
        number="INV-2026-0001",
        issue_date=date(2026, 1, 10),
        due_date=date(2026, 2, 9),
        currency="GBP",
        buyer_reference="PO-778",
        payment_means_code="30",
        payment_terms="Net 30",
        note=None,
        exemption_reason=None,
        seller=Party("Blue Harbour Ltd", "1 Harbour Road", "Bristol", "BS1 4AA", "GB", "01234567", "GB123456789"),
        buyer=Party("Northwind Traders", "2 Market Street", "Leeds", "LS1 2AB", "GB", None, "GB987654321"),
        lines=(Line(1, "Consulting", 1, 100_000, 100_000, "S", 2000, 20_000),),
        tax_subtotals=(TaxSubtotal("S", 2000, 100_000, 20_000),),
        seller_vat_registered=True,
        line_total=100_000,
        tax_total=20_000,
        grand_total=120_000,
        due=120_000,
    )




def _official(status: str = "pass"):
    from src.services.einvoice_validation import OfficialValidation

    return OfficialValidation(
        status=status,
        syntax="ubl",
        profile="en16931",
        xsd={"status": "pass", "errors": []},
        schematron={"status": "pass", "violations": []},
    )

def _client() -> AsyncClient:
    app.dependency_overrides[get_db] = lambda: SimpleNamespace()
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


def _clear() -> None:
    app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_the_ubl_endpoint_returns_xml_that_parses() -> None:
    doc = _document()
    with patch(
        "src.services.e_invoice.EInvoiceService.generate",
        new_callable=AsyncMock,
        return_value=(EInvoiceService.to_ubl(doc), doc),
    ):
        async with _client() as client:
            try:
                response = await client.get(f"/api/v1/invoices/{INVOICE_ID}/e-invoice")
            finally:
                _clear()

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    assert 'filename="INV-2026-0001-ubl.xml"' in response.headers["content-disposition"]
    assert response.headers["x-einvoice-profile"] == "en16931"
    root = ET.fromstring(response.content)
    assert root.tag.endswith("Invoice")


@pytest.mark.asyncio
async def test_the_cii_endpoint_returns_the_facturx_document() -> None:
    doc = _document(profile="facturx")
    with patch(
        "src.services.e_invoice.EInvoiceService.generate",
        new_callable=AsyncMock,
        return_value=(EInvoiceService.to_cii(doc), doc),
    ) as generate:
        async with _client() as client:
            try:
                response = await client.get(
                    f"/api/v1/invoices/{INVOICE_ID}/e-invoice",
                    params={"format": "cii", "profile": "facturx"},
                )
            finally:
                _clear()

    assert response.status_code == 200
    assert generate.await_args.kwargs["syntax"] == "cii"
    assert generate.await_args.kwargs["profile"] == "facturx"
    assert b"CrossIndustryInvoice" in response.content


@pytest.mark.asyncio
async def test_a_dry_run_answers_json_not_xml() -> None:
    doc = _document()
    with patch(
        "src.services.e_invoice.EInvoiceService.validate_only",
        new_callable=AsyncMock,
        return_value=(doc, []),
    ), patch(
        "src.services.einvoice_validation.EInvoiceValidationService.validate",
        new_callable=AsyncMock,
        return_value=_official(),
    ):
        async with _client() as client:
            try:
                response = await client.get(
                    f"/api/v1/invoices/{INVOICE_ID}/e-invoice",
                    params={"dry_run": "true"},
                )
            finally:
                _clear()

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["violations"] == []
    assert body["totals"]["grand_total"] == 120_000
    assert body["official"]["status"] == "pass"
    assert body["official"]["valid"] is True


@pytest.mark.asyncio
async def test_an_invalid_invoice_returns_every_violation() -> None:
    violations = [
        {"rule": "BR-CO-10", "bt": "BT-106", "message": "line sum mismatch"},
        {"rule": "BR-13", "bt": "BT-50", "message": "buyer has no address line"},
    ]
    with patch(
        "src.services.e_invoice.EInvoiceService.generate",
        new_callable=AsyncMock,
        side_effect=EInvoiceInvalidError(violations),
    ):
        async with _client() as client:
            try:
                response = await client.get(f"/api/v1/invoices/{INVOICE_ID}/e-invoice")
            finally:
                _clear()

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["type"] == "e_invoice_invalid"
    assert [v["rule"] for v in detail["violations"]] == ["BR-CO-10", "BR-13"]


@pytest.mark.asyncio
async def test_a_draft_returns_409_with_its_code() -> None:
    with patch(
        "src.services.e_invoice.EInvoiceService.generate",
        new_callable=AsyncMock,
        side_effect=EInvoiceNotIssuedError("draft", False),
    ):
        async with _client() as client:
            try:
                response = await client.get(f"/api/v1/invoices/{INVOICE_ID}/e-invoice")
            finally:
                _clear()

    assert response.status_code == 409
    assert response.json()["detail"]["type"] == "e_invoice_not_issued"


@pytest.mark.asyncio
async def test_an_unknown_format_is_refused_by_the_query_validator() -> None:
    async with _client() as client:
        try:
            response = await client.get(
                f"/api/v1/invoices/{INVOICE_ID}/e-invoice",
                params={"format": "xrechnung"},
            )
        finally:
            _clear()

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_a_dry_run_reports_an_invalid_invoice_with_200_not_422() -> None:
    """The whole point of dry_run: see the problems before generating anything."""
    doc = _document()
    violations = [
        {"rule": "BR-CO-10", "bt": "BT-106", "message": "line sum mismatch"}
    ]
    with patch(
        "src.services.e_invoice.EInvoiceService.validate_only",
        new_callable=AsyncMock,
        return_value=(doc, violations),
    ), patch(
        "src.services.einvoice_validation.EInvoiceValidationService.validate",
        new_callable=AsyncMock,
        return_value=_official(),
    ):
        async with _client() as client:
            try:
                response = await client.get(
                    f"/api/v1/invoices/{INVOICE_ID}/e-invoice",
                    params={"dry_run": "true"},
                )
            finally:
                _clear()

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["violations"] == violations


@pytest.mark.asyncio
async def test_the_error_body_carries_type_and_code() -> None:
    with patch(
        "src.services.e_invoice.EInvoiceService.generate",
        new_callable=AsyncMock,
        side_effect=EInvoiceInvalidError(
            [{"rule": "BR-06", "bt": "BT-31", "message": "no VAT id"}]
        ),
    ):
        async with _client() as client:
            try:
                response = await client.get(f"/api/v1/invoices/{INVOICE_ID}/e-invoice")
            finally:
                _clear()

    detail = response.json()["detail"]
    assert detail["type"] == detail["code"] == "e_invoice_invalid"
