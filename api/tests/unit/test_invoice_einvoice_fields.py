"""F64-2a — the three e-invoice fields on the invoice contract.

They are accepted on create and on a draft update, and echoed in the response;
a PATCH that names them counts as a field (the empty-PATCH guard still holds).
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from pydantic import ValidationError

from src.validators.invoice import (
    InvoiceCreate,
    InvoiceLineCreate,
    InvoiceResponse,
    InvoiceUpdate,
)


def _line() -> InvoiceLineCreate:
    return InvoiceLineCreate(
        description="Consulting", quantity=1, unit_price=100_000, vat_rate="20%"
    )


def _create(**overrides) -> InvoiceCreate:
    values = dict(
        contact_id=uuid.uuid4(),
        issue_date=date(2026, 1, 10),
        due_date=date(2026, 2, 9),
        lines=[_line()],
    )
    values.update(overrides)
    return InvoiceCreate(**values)


def test_create_accepts_the_e_invoice_fields() -> None:
    invoice = _create(
        buyer_reference="PO-778",
        payment_means_code="30",
        vat_exemption_reason="VAT Act 1994, Schedule 8",
    )

    assert invoice.buyer_reference == "PO-778"
    assert invoice.payment_means_code == "30"
    assert invoice.vat_exemption_reason.startswith("VAT Act")


def test_create_defaults_them_to_none() -> None:
    invoice = _create()

    assert invoice.buyer_reference is None
    assert invoice.payment_means_code is None
    assert invoice.vat_exemption_reason is None


def test_a_buyer_reference_longer_than_the_column_is_refused() -> None:
    with pytest.raises(ValidationError):
        _create(buyer_reference="X" * 101)


def test_update_accepts_the_e_invoice_fields_and_counts_as_a_field() -> None:
    update = InvoiceUpdate(buyer_reference="PO-999")

    assert update.buyer_reference == "PO-999"
    assert "buyer_reference" in update.model_fields_set


def test_an_empty_patch_is_still_refused() -> None:
    with pytest.raises(ValidationError):
        InvoiceUpdate()


def test_the_response_carries_the_fields() -> None:
    response = InvoiceResponse(
        id=uuid.uuid4(),
        contact_id=uuid.uuid4(),
        status="sent",
        issue_date=date(2026, 1, 10),
        due_date=date(2026, 2, 9),
        subtotal=100_000,
        vat_total=20_000,
        total=120_000,
        currency="GBP",
        buyer_reference="PO-778",
        payment_means_code="30",
        vat_exemption_reason=None,
        created_at="2026-01-10T00:00:00Z",
        updated_at="2026-01-10T00:00:00Z",
    )

    assert response.buyer_reference == "PO-778"
    assert response.payment_means_code == "30"
