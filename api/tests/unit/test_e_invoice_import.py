"""F64-2b — importing a supplier's e-invoice: the round trip and the refusals.

The strongest test here builds an EN 16931 invoice with F64-2a's own serialiser
and reads it back: the two directions must agree on every field, or one of them
is wrong.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.e_invoice import EInvoice, EInvoiceService, Line, Party, TaxSubtotal
from src.services.e_invoice_import import (
    EInvoiceImportService,
    ImportArithmeticError,
    ImportFxRateRequiredError,
    ImportNotAnInvoiceError,
    ImportReverseChargeError,
    ImportSupplierUnknownError,
    ImportUnsafeError,
    ImportUnsupportedError,
)


def _document(
    *,
    number="SUP-2026-0042",
    currency="GBP",
    category="S",
    rate_bp=2000,
    tax=20_000,
    net=100_000,
    type_seller="Contoso Supplies",
) -> EInvoice:
    return EInvoice(
        profile="en16931",
        number=number,
        issue_date=date(2026, 3, 1),
        due_date=date(2026, 3, 31),
        currency=currency,
        buyer_reference=None,
        payment_means_code=None,
        payment_terms=None,
        note=None,
        exemption_reason="Exempt supply" if category == "E" else None,
        seller=Party(
            type_seller, "9 Supplier Way", "Manchester", "M1 1AA", "GB",
            None, "GB111222333",
        ),
        buyer=Party(
            "Blue Harbour Ltd", "1 Harbour Road", "Bristol", "BS1 4AA", "GB",
            "01234567", "GB123456789",
        ),
        lines=(Line(1, "Consulting", 1, net, net, category, rate_bp, tax),),
        tax_subtotals=(TaxSubtotal(category, rate_bp, net, tax),),
        seller_vat_registered=True,
        line_total=net,
        tax_total=tax,
        grand_total=net + tax,
        due=net + tax,
    )


def _ubl(**kwargs) -> bytes:
    return EInvoiceService.to_ubl(_document(**kwargs))


def _cii(**kwargs) -> bytes:
    return EInvoiceService.to_cii(_document(**kwargs))


# ---------------------------------------------------------------------------
# The round trip
# ---------------------------------------------------------------------------


def test_a_ubl_invoice_we_emitted_imports_field_for_field() -> None:
    document = EInvoiceImportService.parse(_ubl())

    assert document.syntax == "ubl"
    assert document.number == "SUP-2026-0042"
    assert document.issue_date == date(2026, 3, 1)
    assert document.due_date == date(2026, 3, 31)
    assert document.currency == "GBP"
    assert document.supplier_name == "Contoso Supplies"
    assert document.supplier_vat == "GB111222333"
    assert document.supplier_city == "Manchester"
    assert document.buyer_name == "Blue Harbour Ltd"
    assert document.line_total == 100_000
    assert document.tax_total == 20_000
    assert document.grand_total == 120_000
    line = document.lines[0]
    assert (line.description, int(line.quantity), line.unit_price, line.net) == (
        "Consulting", 1, 100_000, 100_000
    )
    assert (line.category, line.rate_bp, line.tax) == ("S", 2000, 20_000)


def test_a_cii_invoice_we_emitted_imports_field_for_field() -> None:
    document = EInvoiceImportService.parse(_cii())

    assert document.syntax == "cii"
    assert document.number == "SUP-2026-0042"
    assert document.issue_date == date(2026, 3, 1)
    assert document.due_date == date(2026, 3, 31)
    assert document.currency == "GBP"
    assert document.supplier_name == "Contoso Supplies"
    assert document.supplier_vat == "GB111222333"
    assert document.line_total == 100_000
    assert document.tax_total == 20_000
    assert document.grand_total == 120_000


def test_an_exempt_document_round_trips_with_no_tax() -> None:
    document = EInvoiceImportService.parse(_ubl(category="E", rate_bp=0, tax=0))

    assert document.lines[0].category == "E"
    assert document.lines[0].tax == 0
    assert document.tax_total == 0
    assert document.grand_total == 100_000


# ---------------------------------------------------------------------------
# The refusals
# ---------------------------------------------------------------------------


def test_a_credit_note_is_not_a_bill() -> None:
    payload = _ubl().replace(b"<cbc:InvoiceTypeCode>380", b"<cbc:InvoiceTypeCode>381")

    with pytest.raises(ImportNotAnInvoiceError) as raised:
        EInvoiceImportService.parse(payload)

    assert raised.value.code == "e_invoice_import_not_an_invoice"


def test_a_reverse_charge_line_is_refused_by_name() -> None:
    with pytest.raises(ImportReverseChargeError) as raised:
        EInvoiceImportService.parse(_ubl(category="AE", rate_bp=0, tax=0))

    assert raised.value.code == "e_invoice_import_reverse_charge_unsupported"


def test_a_doctype_is_refused() -> None:
    payload = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]>' + _ubl()

    with pytest.raises(ImportUnsafeError) as raised:
        EInvoiceImportService.parse(payload)

    assert raised.value.code == "e_invoice_import_unsafe"


def test_a_non_e_invoice_root_is_refused() -> None:
    with pytest.raises(ImportUnsupportedError):
        EInvoiceImportService.parse(b"<Invoice><x/></Invoice>")


def test_a_document_that_does_not_add_up_is_refused_with_the_figures() -> None:
    payload = _ubl().replace(
        b"<cbc:TaxInclusiveAmount currencyID=\"GBP\">1200.00",
        b"<cbc:TaxInclusiveAmount currencyID=\"GBP\">999.00",
    )

    with pytest.raises(ImportArithmeticError) as raised:
        EInvoiceImportService.parse(payload)

    assert raised.value.code == "e_invoice_import_arithmetic"
    assert "999.00" in raised.value.message


def test_a_line_that_does_not_match_quantity_times_price_is_refused() -> None:
    payload = _ubl().replace(
        b"<cbc:LineExtensionAmount currencyID=\"GBP\">1000.00",
        b"<cbc:LineExtensionAmount currencyID=\"GBP\">900.00",
    )

    with pytest.raises(ImportArithmeticError) as raised:
        EInvoiceImportService.parse(payload)

    assert raised.value.code == "e_invoice_import_arithmetic"


# ---------------------------------------------------------------------------
# The import step (no database writes on a refusal)
# ---------------------------------------------------------------------------


def _db(*, contacts=None) -> MagicMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = contacts or []
    result.scalars.return_value.first.return_value = None
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    db.flush = AsyncMock()
    return db


@pytest.mark.asyncio
async def test_a_foreign_currency_document_needs_a_rate_before_any_write() -> None:
    entity = SimpleNamespace(id=uuid.uuid4(), currency="GBP", name="Blue Harbour Ltd")
    db = _db()
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=entity,
    ):
        with pytest.raises(ImportFxRateRequiredError) as raised:
            await EInvoiceImportService.import_document(
                db,
                _ubl(currency="EUR"),
                expense_account_code="5000",
            )

    assert raised.value.code == "fx_rate_required"
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_an_unknown_supplier_is_refused_without_creating_one() -> None:
    entity = SimpleNamespace(id=uuid.uuid4(), currency="GBP", name="Blue Harbour Ltd")
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=entity,
    ):
        with pytest.raises(ImportSupplierUnknownError) as raised:
            await EInvoiceImportService.import_document(
                _db(contacts=[]),
                _ubl(),
                expense_account_code="5000",
            )

    assert raised.value.code == "e_invoice_import_supplier_unknown"
    assert "create_supplier=true" in raised.value.message


@pytest.mark.asyncio
async def test_a_near_duplicate_supplier_is_a_question_not_a_second_card() -> None:
    entity = SimpleNamespace(id=uuid.uuid4(), currency="GBP", name="Blue Harbour Ltd")
    existing = SimpleNamespace(
        id=uuid.uuid4(), type="supplier", name="Contoso Supply Ltd",
        vat_number=None, address_line1=None, city=None, postcode=None, country="GB",
    )
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=entity,
    ):
        with pytest.raises(ImportSupplierUnknownError) as raised:
            await EInvoiceImportService.import_document(
                _db(contacts=[existing]),
                _ubl(),
                expense_account_code="5000",
            )

    assert raised.value.candidates == ["Contoso Supply Ltd"]


# ---------------------------------------------------------------------------
# Verification findings
# ---------------------------------------------------------------------------


def test_bt106_and_bt109_are_read_from_their_own_elements() -> None:
    """A false LineExtensionAmount (BT-106) must not hide behind BT-109."""
    payload = _ubl().replace(
        b"<cbc:LineExtensionAmount currencyID=\"GBP\">1000.00",
        b"<cbc:LineExtensionAmount currencyID=\"GBP\">900.00",
    )

    with pytest.raises(ImportArithmeticError) as raised:
        EInvoiceImportService.parse(payload)

    assert "900.00" in raised.value.message


def test_a_standard_rated_line_without_a_rate_is_refused() -> None:
    payload = _ubl().replace(
        b"<cbc:Percent>20</cbc:Percent>", b""
    )

    with pytest.raises(ImportArithmeticError) as raised:
        EInvoiceImportService.parse(payload)

    assert "BR-S-05" in {v["rule"] for v in raised.value.violations}


def test_allowances_are_refused_not_silently_dropped() -> None:
    payload = _ubl().replace(
        b"<cac:LegalMonetaryTotal>",
        b"<cac:AllowanceCharge><cbc:ChargeIndicator>false</cbc:ChargeIndicator>"
        b"<cbc:Amount currencyID=\"GBP\">50.00</cbc:Amount></cac:AllowanceCharge>"
        b"<cac:LegalMonetaryTotal>",
        1,
    )

    with pytest.raises(Exception) as raised:
        EInvoiceImportService.parse(payload)

    assert getattr(raised.value, "code", "") == "e_invoice_import_allowances_unsupported"


@pytest.mark.asyncio
async def test_an_invoice_addressed_to_another_company_is_refused() -> None:
    from src.services.e_invoice_import import ImportWrongBuyerError

    entity = SimpleNamespace(
        id=uuid.uuid4(), currency="GBP", name="Blue Harbour Ltd",
        vat_number="GB999999999",
    )
    with patch(
        "src.services.entity_service.get_active_entity",
        new_callable=AsyncMock,
        return_value=entity,
    ):
        with pytest.raises(ImportWrongBuyerError) as raised:
            await EInvoiceImportService.import_document(
                _db(contacts=[]),
                _ubl(),
                expense_account_code="5000",
            )

    assert raised.value.code == "e_invoice_import_wrong_buyer"


def test_a_non_finite_amount_is_refused_not_crashed() -> None:
    payload = _ubl().replace(
        b"<cbc:TaxInclusiveAmount currencyID=\"GBP\">1200.00",
        b"<cbc:TaxInclusiveAmount currencyID=\"GBP\">Infinity",
    )

    with pytest.raises(ImportArithmeticError):
        EInvoiceImportService.parse(payload)


def test_derived_line_vat_floors_like_the_ledger() -> None:
    from src.services.e_invoice_import import _derived_line_tax
    from src.services.tax_rate_service import tax_from_net

    assert _derived_line_tax(3, "S", 2000) == tax_from_net(3, 2000) == 0
    assert _derived_line_tax(99, "S", 2000) == tax_from_net(99, 2000) == 19
    assert _derived_line_tax(1000, "Z", 0) == 0
    assert _derived_line_tax(1000, "E", 0) == 0


def test_a_malformed_rate_is_a_named_refusal_not_a_500() -> None:
    import pytest as _pytest

    from src.services.e_invoice_import import (
        EInvoiceImportError,
        _rate_bp,
    )

    with _pytest.raises(EInvoiceImportError) as refused:
        _rate_bp("abc")
    assert "not a usable percentage" in refused.value.message


def test_a_rate_above_one_hundred_percent_is_refused() -> None:
    import pytest as _pytest

    from src.services.e_invoice_import import (
        EInvoiceImportError,
        _rate_bp,
    )

    with _pytest.raises(EInvoiceImportError) as refused:
        _rate_bp("101")
    assert "outside 0-100%" in refused.value.message


def test_a_negative_rate_is_refused() -> None:
    import pytest as _pytest

    from src.services.e_invoice_import import (
        EInvoiceImportError,
        _rate_bp,
    )

    with _pytest.raises(EInvoiceImportError) as refused:
        _rate_bp("-5")
    assert "outside 0-100%" in refused.value.message


def test_a_non_finite_rate_is_refused() -> None:
    import pytest as _pytest

    from src.services.e_invoice_import import (
        EInvoiceImportError,
        _rate_bp,
    )

    with _pytest.raises(EInvoiceImportError):
        _rate_bp("NaN")
