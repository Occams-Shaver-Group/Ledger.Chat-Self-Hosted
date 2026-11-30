"""F64-2a — the EN 16931 semantic document and its two syntaxes.

Hand-built rows through :meth:`EInvoiceService.build`: the mapping, every rule
that refuses, and the guarantee that UBL and CII carry the same figures.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from xml.etree import ElementTree as ET

import pytest

from src.services.e_invoice import (
    CAC_NS,
    CBC_NS,
    CII_RAM,
    CII_RSM,
    EN16931_UBL,
    FACTURX_CII,
    UBL_NS,
    EInvoiceInvalidError,
    EInvoiceNotIssuedError,
    EInvoiceService,
    amount,
    rate,
)

ENTITY_ID = uuid.uuid4()
CONTACT_ID = uuid.uuid4()


def _entity(**overrides) -> SimpleNamespace:
    values = dict(
        id=ENTITY_ID,
        name="Blue Harbour Ltd",
        address_line1="1 Harbour Road",
        address_line2=None,
        city="Bristol",
        postcode="BS1 4AA",
        country="GB",
        company_number="01234567",
        vat_number="GB123456789",
        vat_registered=True,
        currency="GBP",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _contact(**overrides) -> SimpleNamespace:
    values = dict(
        id=CONTACT_ID,
        type="customer",
        name="Northwind Traders",
        company=None,
        address_line1="2 Market Street",
        address_line2=None,
        city="Leeds",
        postcode="LS1 2AB",
        country="GB",
        vat_number="GB987654321",
        payment_terms="Net 30",
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _line(
    description="Consulting",
    quantity=1,
    unit_price=100_000,
    vat_rate="20%",
    vat_rate_bp=2000,
    vat_amount=20_000,
    reverse_charge=False,
) -> SimpleNamespace:
    return SimpleNamespace(
        description=description,
        quantity=quantity,
        unit_price=unit_price,
        vat_rate=vat_rate,
        vat_rate_bp=vat_rate_bp,
        vat_amount=vat_amount,
        reverse_charge=reverse_charge,
        revenue_account_code="4000",
    )


def _invoice(lines=None, **overrides) -> SimpleNamespace:
    lines = lines or [_line()]
    subtotal = sum(line.unit_price * line.quantity for line in lines)
    vat_total = sum(line.vat_amount for line in lines)
    values = dict(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        status="sent",
        issue_date=date(2026, 1, 10),
        due_date=date(2026, 2, 9),
        currency="GBP",
        subtotal=subtotal,
        vat_total=vat_total,
        total=subtotal + vat_total,
        notes="Thank you for your business",
        buyer_reference="PO-778",
        payment_means_code="30",
        vat_exemption_reason=None,
        contact=_contact(),
        lines=lines,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _db(invoice: SimpleNamespace, entity: SimpleNamespace | None = None) -> MagicMock:
    entity = entity or _entity()

    async def get(model, pk, **kwargs):
        name = getattr(model, "__name__", "")
        if name == "Invoice":
            return invoice
        if name == "Entity":
            return entity
        return None

    result = MagicMock()
    result.scalars.return_value.first.return_value = invoice
    db = MagicMock()
    db.get = AsyncMock(side_effect=get)
    db.execute = AsyncMock(return_value=result)
    return db


async def _build(invoice, entity=None, profile="en16931"):
    with patch(
        "src.services.invoice_service.InvoiceService._invoice_entity_scope",
        new_callable=AsyncMock,
        return_value=ENTITY_ID,
    ):
        return await EInvoiceService.build(
            _db(invoice, entity), invoice.id, profile=profile
        )


def _xml(payload: bytes) -> ET.Element:
    return ET.fromstring(payload)


def _find(root, ns, path):
    return root.find(path, ns)


NS_UBL = {"": UBL_NS, "cac": CAC_NS, "cbc": CBC_NS}
NS_CII = {"rsm": CII_RSM, "ram": CII_RAM}


# ---------------------------------------------------------------------------
# Mapping and arithmetic
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_two_rate_invoice_maps_to_S_and_Z() -> None:
    invoice = _invoice(
        lines=[
            _line("Consulting", unit_price=100_000, vat_rate_bp=2000, vat_amount=20_000),
            _line(
                "Zero-rated book", unit_price=5_000, vat_rate="0%",
                vat_rate_bp=0, vat_amount=0,
            ),
        ]
    )
    document = await _build(invoice)

    assert [(s.category, s.rate_bp, s.taxable, s.tax) for s in document.tax_subtotals] == [
        ("S", 2000, 100_000, 20_000),
        ("Z", 0, 5_000, 0),
    ]
    assert document.line_total == 105_000
    assert document.tax_total == 20_000
    assert document.grand_total == 125_000


@pytest.mark.asyncio
async def test_the_ubl_document_carries_the_figures_and_the_identifier() -> None:
    document = await _build(_invoice())
    root = _xml(EInvoiceService.to_ubl(document))

    assert root.find("cbc:CustomizationID", NS_UBL).text == EN16931_UBL
    assert root.find("cbc:ID", NS_UBL).text == "INV-2026-0001"
    assert root.find("cbc:DocumentCurrencyCode", NS_UBL).text == "GBP"
    assert root.find("cbc:BuyerReference", NS_UBL).text == "PO-778"
    totals = root.find("cac:LegalMonetaryTotal", NS_UBL)
    assert totals.find("cbc:TaxExclusiveAmount", NS_UBL).text == "1000.00"
    assert totals.find("cbc:TaxInclusiveAmount", NS_UBL).text == "1200.00"
    tax = root.find("cac:TaxTotal/cac:TaxSubtotal", NS_UBL)
    assert tax.find("cac:TaxCategory/cbc:ID", NS_UBL).text == "S"
    assert tax.find("cac:TaxCategory/cbc:Percent", NS_UBL).text == "20"


@pytest.mark.asyncio
async def test_the_cii_document_carries_the_facturx_guideline_and_the_figures() -> None:
    document = await _build(_invoice(), profile="facturx")
    root = _xml(EInvoiceService.to_cii(document))

    guideline = root.find(
        "rsm:ExchangedDocumentContext/"
        "ram:GuidelineSpecifiedDocumentContextParameter/ram:ID",
        NS_CII,
    )
    assert guideline.text == FACTURX_CII
    summation = root.find(
        "rsm:SupplyChainTradeTransaction/"
        "ram:ApplicableHeaderTradeSettlement/"
        "ram:SpecifiedTradeSettlementHeaderMonetarySummation",
        NS_CII,
    )
    assert summation.find("ram:LineTotalAmount", NS_CII).text == "1000.00"
    assert summation.find("ram:TaxTotalAmount", NS_CII).text == "200.00"
    assert summation.find("ram:GrandTotalAmount", NS_CII).text == "1200.00"


@pytest.mark.asyncio
async def test_both_syntaxes_carry_the_same_semantic_figures() -> None:
    invoice = _invoice(
        lines=[
            _line("Consulting", quantity=3, unit_price=33_333, vat_amount=19_999),
            _line("Zero", unit_price=1_000, vat_rate="0%", vat_rate_bp=0, vat_amount=0),
        ]
    )
    document = await _build(invoice)
    ubl = _xml(EInvoiceService.to_ubl(document))
    cii = _xml(EInvoiceService.to_cii(document))

    ubl_totals = ubl.find("cac:LegalMonetaryTotal", NS_UBL)
    cii_totals = cii.find(
        "rsm:SupplyChainTradeTransaction/ram:ApplicableHeaderTradeSettlement/"
        "ram:SpecifiedTradeSettlementHeaderMonetarySummation",
        NS_CII,
    )
    pairs = [
        (ubl.find("cbc:ID", NS_UBL).text, cii.find("rsm:ExchangedDocument/ram:ID", NS_CII).text),
        (
            ubl_totals.find("cbc:TaxExclusiveAmount", NS_UBL).text,
            cii_totals.find("ram:TaxBasisTotalAmount", NS_CII).text,
        ),
        (
            ubl_totals.find("cbc:TaxInclusiveAmount", NS_UBL).text,
            cii_totals.find("ram:GrandTotalAmount", NS_CII).text,
        ),
    ]
    for left, right in pairs:
        assert left == right
    # Both documents list the same number of lines.
    assert len(ubl.findall("cac:InvoiceLine", NS_UBL)) == len(
        cii.findall(
            "rsm:SupplyChainTradeTransaction/"
            "ram:IncludedSupplyChainTradeLineItem",
            NS_CII,
        )
    )


@pytest.mark.asyncio
async def test_the_same_invoice_renders_identical_bytes() -> None:
    document = await _build(_invoice())

    first = EInvoiceService.to_ubl(document)
    second = EInvoiceService.to_ubl(document)
    assert first == second
    assert EInvoiceService.to_cii(document) == EInvoiceService.to_cii(document)


def test_amount_and_rate_rendering() -> None:
    assert amount(123_456) == "1234.56"
    assert amount(0) == "0.00"
    assert amount(-500) == "-5.00"
    assert rate(2000) == "20"
    assert rate(825) == "8.25"
    assert rate(0) == "0"


# ---------------------------------------------------------------------------
# The refusals
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_draft_is_refused_by_name() -> None:
    with pytest.raises(EInvoiceNotIssuedError) as raised:
        await _build(_invoice(status="draft", reference=None))

    assert raised.value.code == "e_invoice_not_issued"
    assert "approve" in raised.value.message.lower()


@pytest.mark.asyncio
async def test_an_exempt_line_without_a_reason_is_refused() -> None:
    invoice = _invoice(
        lines=[
            _line(
                "Exempt tuition", vat_rate="exempt", vat_rate_bp=0, vat_amount=0
            )
        ]
    )

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    rules = {v["rule"] for v in raised.value.violations}
    assert "BR-E-10" in rules


@pytest.mark.asyncio
async def test_reverse_charge_without_the_buyers_vat_id_is_refused() -> None:
    invoice = _invoice(
        lines=[
            _line(
                "Reverse charge services",
                vat_rate="0%",
                vat_rate_bp=0,
                vat_amount=0,
                reverse_charge=True,
            )
        ]
    )
    invoice.contact = _contact(vat_number=None)

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    assert "BR-AE-03" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_a_total_that_disagrees_with_the_lines_is_refused() -> None:
    invoice = _invoice()
    invoice.subtotal = 90_000  # lines say 100,000

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    assert "BR-CO-10" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_a_tax_total_that_disagrees_with_the_subtotals_is_refused() -> None:
    invoice = _invoice()
    invoice.vat_total = 15_000  # subtotals say 20,000

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    assert "BR-CO-15" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_facturx_requires_a_buyer_reference() -> None:
    invoice = _invoice(buyer_reference=None)

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice, profile="facturx")

    assert "BR-FR-BUYER-REF" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_the_peppol_only_fields_are_optional_for_en16931() -> None:
    invoice = _invoice(buyer_reference=None, payment_means_code=None)
    document = await _build(invoice)
    assert document.buyer_reference is None


@pytest.mark.asyncio
async def test_a_missing_buyer_address_is_refused() -> None:
    invoice = _invoice()
    invoice.contact = _contact(address_line1=None)

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    assert "BR-13" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_an_unknown_syntax_is_refused() -> None:
    document = await _build(_invoice())
    from src.services.e_invoice import EInvoiceError

    with pytest.raises(EInvoiceError):
        EInvoiceService.render(document, "xrechnung")


@pytest.mark.asyncio
async def test_all_violations_are_reported_at_once() -> None:
    invoice = _invoice()
    invoice.subtotal = 90_000
    invoice.contact = _contact(address_line1=None, vat_number=None)

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    rules = {v["rule"] for v in raised.value.violations}
    assert {"BR-CO-10", "BR-13"} <= rules


# ---------------------------------------------------------------------------
# Verification findings
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_sales_tax_line_is_refused_not_presented_as_eu_vat() -> None:
    line = _line("Ohio sale", unit_price=100_000, vat_rate="8.25%",
                 vat_rate_bp=825, vat_amount=8_250)
    line.tax_jurisdiction_id = uuid.uuid4()  # a US nexus row
    invoice = _invoice(lines=[line])

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice)

    assert "EINV-TAX-SYSTEM" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_a_vat_registered_seller_without_a_vat_id_is_refused_even_at_zero() -> None:
    invoice = _invoice(
        lines=[_line("Zero", unit_price=10_000, vat_rate="0%",
                     vat_rate_bp=0, vat_amount=0)]
    )
    entity = _entity(vat_number=None)

    with pytest.raises(EInvoiceInvalidError) as raised:
        await _build(invoice, entity)

    assert "BR-06" in {v["rule"] for v in raised.value.violations}


@pytest.mark.asyncio
async def test_an_unregistered_seller_needs_no_vat_id() -> None:
    invoice = _invoice(
        lines=[_line("Zero", unit_price=10_000, vat_rate="0%",
                     vat_rate_bp=0, vat_amount=0)]
    )
    entity = _entity(vat_number=None, vat_registered=False)

    document = await _build(invoice, entity)
    assert document.seller.vat_id is None


@pytest.mark.asyncio
async def test_the_cii_guideline_follows_the_profile_not_the_syntax() -> None:
    from src.services.e_invoice import EN16931_CII

    core = await _build(_invoice(), profile="en16931")
    facturx = await _build(_invoice(buyer_reference="PO-1"), profile="facturx")

    core_root = _xml(EInvoiceService.to_cii(core))
    facturx_root = _xml(EInvoiceService.to_cii(facturx))
    path = (
        "rsm:ExchangedDocumentContext/"
        "ram:GuidelineSpecifiedDocumentContextParameter/ram:ID"
    )
    assert core_root.find(path, NS_CII).text == EN16931_CII
    assert facturx_root.find(path, NS_CII).text.endswith("factur-x.eu:1p0:en16931")


@pytest.mark.asyncio
async def test_the_official_rules_forbid_line_level_tax_elements() -> None:
    """F64-2d: UBL-CR-561 and CII-SR-182, found by the official Schematron.

    The line VAT is still carried — at document level (BT-117 and the tax
    subtotals) — but the per-line syntax elements the rules forbid are gone.
    """
    document = await _build(_invoice())
    ubl = _xml(EInvoiceService.to_ubl(document))
    cii = _xml(EInvoiceService.to_cii(document))

    assert ubl.find("cac:InvoiceLine/cac:TaxTotal", NS_UBL) is None
    assert cii.find(
        "rsm:SupplyChainTradeTransaction/"
        "ram:IncludedSupplyChainTradeLineItem/"
        "ram:SpecifiedLineTradeSettlement/"
        "ram:ApplicableTradeTax/ram:CalculatedAmount",
        NS_CII,
    ) is None

    assert ubl.find("cac:TaxTotal/cbc:TaxAmount", NS_UBL).text == "200.00"
    assert cii.find(
        ".//ram:SpecifiedTradeSettlementHeaderMonetarySummation/"
        "ram:TaxTotalAmount",
        NS_CII,
    ).text == "200.00"


@pytest.mark.asyncio
async def test_cii_billed_quantity_is_a_ram_element_not_udt() -> None:
    """A round-trip import caught this: CII puts BilledQuantity in `ram`."""
    document = await _build(_invoice())
    root = _xml(EInvoiceService.to_cii(document))

    assert root.find(
        "rsm:SupplyChainTradeTransaction/"
        "ram:IncludedSupplyChainTradeLineItem/"
        "ram:SpecifiedLineTradeDelivery/ram:BilledQuantity",
        NS_CII,
    ) is not None
    assert root.find(
        "rsm:SupplyChainTradeTransaction/"
        "ram:IncludedSupplyChainTradeLineItem/"
        "ram:SpecifiedLineTradeDelivery/udt:BilledQuantity",
        {"rsm": CII_RSM, "ram": CII_RAM,
         "udt": "urn:un:unece:uncefact:data:standard:UnqualifiedDataType:100"},
    ) is None
