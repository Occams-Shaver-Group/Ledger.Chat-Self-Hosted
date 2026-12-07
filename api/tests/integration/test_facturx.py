"""F64-2c — the hybrid Factur-X document.

Contract `docs/loop/f64/CONTRACT-F64-2c.md`. WeasyPrint cannot run here, so
the source PDF is a stub stored through the F53 archive path; the structure
of the hybrid is what these tests prove.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import timedelta
from io import BytesIO

import pytest
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DictionaryObject
from sqlalchemy import select

from src.models.document import Document
from src.models.invoice import Invoice
from src.services.document_service import DocumentService
from src.services.e_invoice import EInvoiceService
from src.services.factur_x import FacturXService
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate
from tests.integration.test_f57_chat_sale_invoice import TODAY, _make_world


@pytest.fixture
async def world():
    w = await _make_world()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


def _stub_pdf() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


async def _issued_invoice(world, *, buyer_reference: str = "PO-2026-0042") -> Invoice:
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            currency="GBP",
            lines=[
                InvoiceLineCreate(
                    description="Consulting",
                    quantity=1,
                    unit_price=100000,
                    vat_rate="20%",
                    revenue_account_code="4000",
                )
            ],
        ),
    )
    outcome = await InvoiceService.approve_invoice(world.db, created.id, None, system_reason="test")
    assert outcome["status"] == "posted"
    invoice = await world.db.get(Invoice, created.id)
    invoice.status = "sent"
    invoice.reference = "INV-2026-0001"
    invoice.buyer_reference = buyer_reference
    await world.db.commit()
    return invoice


async def _expect_build(world, invoice) -> tuple[bytes, bytes]:
    payload, document = await FacturXService.build(world.db, invoice.id)
    cii = EInvoiceService.render(
        await EInvoiceService.build(world.db, invoice.id, profile="facturx"),
        "cii",
    )
    return payload, cii


async def test_the_cii_is_embedded_byte_for_byte(world) -> None:
    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        _stub_pdf(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    payload, cii = await _expect_build(world, invoice)

    reader = PdfReader(BytesIO(payload))
    assert reader.pdf_header == "%PDF-1.7"
    assert list(reader.attachments.keys()) == ["factur-x.xml"]
    assert reader.attachments["factur-x.xml"][0] == cii
    assert b"<rsm:CrossIndustryInvoice" in cii


async def test_the_file_specification_carries_the_pdfa_linkage(world) -> None:
    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        _stub_pdf(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )
    payload, cii = await _expect_build(world, invoice)

    # The raw PDF must carry the PDF-name form /text#2Fxml — a reader that
    # decodes the name would hide pypdf's own '#' escaping (verifier finding).
    assert b"/Subtype /text#2Fxml" in payload
    assert b"#232F" not in payload

    reader = PdfReader(BytesIO(payload))
    filespecs = [
        entry.get_object() for entry in reader.root_object["/AF"]
    ]
    assert len(filespecs) == 1
    filespec = filespecs[0]
    assert filespec["/AFRelationship"] == "/Alternative"
    assert filespec["/F"] == "factur-x.xml"
    assert filespec["/UF"] == "factur-x.xml"
    stream = filespec["/EF"]["/F"].get_object()
    # A reader decodes the PDF name /text#2Fxml back to /text/xml; the raw
    # bytes above prove which form was written.
    assert stream["/Subtype"] == "/text/xml"
    params = stream["/Params"]
    assert params["/Size"] == len(cii)
    # pypdf decodes PDF byte strings to text on read; the raw bytes are what
    # the writer stored (hashlib.md5(cii).digest(), asserted in the unit
    # smoke path). The length proves a 16-byte MD5 was written.
    assert len(params["/CheckSum"]) == len(hashlib.md5(cii).digest())
    assert params["/ModDate"].startswith("D:2026")


async def test_the_xmp_declares_the_factur_x_facts(world) -> None:
    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        _stub_pdf(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )
    payload, _ = await _expect_build(world, invoice)

    reader = PdfReader(BytesIO(payload))
    xmp = reader.root_object["/Metadata"].get_data().decode("utf-8")
    for expected in (
        "<fx:DocumentType>INVOICE</fx:DocumentType>",
        "<fx:DocumentFileName>factur-x.xml</fx:DocumentFileName>",
        "<fx:Version>1.0</fx:Version>",
        "<fx:ConformanceLevel>EN 16931</fx:ConformanceLevel>",
        "<pdfaid:part>3</pdfaid:part>",
        "<pdfaid:conformance>B</pdfaid:conformance>",
        invoice.reference,
    ):
        assert expected in xmp


async def test_two_builds_are_byte_identical(world) -> None:
    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        _stub_pdf(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    first, _ = await FacturXService.build(world.db, invoice.id)
    second, _ = await FacturXService.build(world.db, invoice.id)

    assert first == second


async def test_the_hybrid_is_archived_once_and_linked(world) -> None:
    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        _stub_pdf(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    await FacturXService.build(world.db, invoice.id)
    await FacturXService.build(world.db, invoice.id)

    rows = (
        await world.db.execute(
            select(Document).where(
                Document.invoice_id == invoice.id,
                Document.filename.like("%-factur-x.pdf"),
            )
        )
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].content_type == "application/pdf"
    assert rows[0].content is not None


async def test_a_previous_hybrid_is_never_the_source(world) -> None:
    invoice = await _issued_invoice(world)
    # Only a hybrid-named document exists: the service must not embed into it;
    # a sent invoice with no original refuses by name.
    await DocumentService.store_document(
        world.db,
        _stub_pdf(),
        f"{invoice.reference}-factur-x.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await FacturXService.build(world.db, invoice.id)
    assert refused.value.error_type == "invoice_pdf_not_archived"


async def test_a_non_pdf_source_is_refused_by_name(world) -> None:
    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        b"%PDF-1.4\nthis is not a real pdf",
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await FacturXService.build(world.db, invoice.id)
    assert refused.value.error_type == "facturx_source_pdf_invalid"


async def test_a_draft_is_refused_before_any_pdf_work(world, monkeypatch) -> None:
    invoice = await _issued_invoice(world)
    invoice.status = "draft"
    await world.db.commit()
    rendered = _stub_pdf()

    from src.services import invoice_service

    calls = []

    async def _fake_generate_pdf(db, row):  # noqa: ANN001
        calls.append(row.id)
        return rendered

    monkeypatch.setattr(
        invoice_service.InvoiceService, "generate_pdf", _fake_generate_pdf
    )

    # A draft is not an issued invoice: the CII build refuses first. This
    # proves the source path is never reached for a draft.
    from src.services.e_invoice import EInvoiceError

    with pytest.raises(EInvoiceError):
        await FacturXService.build(world.db, invoice.id)
    assert calls == []


async def test_an_archived_einvoice_xml_is_not_a_pdf_source(world) -> None:
    invoice = await _issued_invoice(world)
    # The e-invoice route archives XML with invoice_id too; it must never be
    # mistaken for the sent PDF.
    await DocumentService.store_document(
        world.db,
        b"<?xml version='1.0'?><Invoice/>",
        "INV-2026-0001-ubl.xml",
        "application/xml",
        invoice_id=invoice.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await FacturXService.build(world.db, invoice.id)
    assert refused.value.error_type == "invoice_pdf_not_archived"


async def test_an_encrypted_source_pdf_is_refused_by_name(world) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.encrypt("secret")
    buffer = BytesIO()
    writer.write(buffer)

    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        buffer.getvalue(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await FacturXService.build(world.db, invoice.id)
    assert refused.value.error_type == "facturx_source_pdf_invalid"


async def test_an_indirect_af_array_is_resolved_not_replaced(world) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    from pypdf.generic import ArrayObject, NameObject

    writer.root_object[NameObject("/AF")] = writer._add_object(ArrayObject())
    buffer = BytesIO()
    writer.write(buffer)

    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        buffer.getvalue(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )
    payload, _ = await _expect_build(world, invoice)

    reader = PdfReader(BytesIO(payload))
    af = reader.root_object["/AF"]
    if hasattr(af, "get_object"):
        af = af.get_object()
    assert len(af) == 1


def test_the_xmp_survives_a_control_character_in_the_number() -> None:
    from xml.etree import ElementTree as ET

    packet = FacturXService._xmp("INV-\x01-2026", __import__("datetime").date(2026, 1, 5))
    ET.fromstring(packet)


async def test_a_pdf_with_an_odd_embedded_files_tree_is_a_named_422(world) -> None:
    from pypdf.generic import DictionaryObject, NameObject

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    names = DictionaryObject()
    # Neither /Names nor /Kids: pypdf refuses this tree on cloning.
    names[NameObject("/EmbeddedFiles")] = DictionaryObject()
    writer.root_object[NameObject("/Names")] = names
    buffer = BytesIO()
    writer.write(buffer)

    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        buffer.getvalue(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await FacturXService.build(world.db, invoice.id)
    assert refused.value.error_type == "facturx_source_pdf_invalid"


async def test_a_direct_af_array_keeps_its_entries(world) -> None:
    from pypdf.generic import ArrayObject, NameObject

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    existing = writer._add_object(DictionaryObject())
    writer.root_object[NameObject("/AF")] = ArrayObject([existing])
    buffer = BytesIO()
    writer.write(buffer)

    invoice = await _issued_invoice(world)
    await DocumentService.store_document(
        world.db,
        buffer.getvalue(),
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )
    payload, _ = await _expect_build(world, invoice)

    reader = PdfReader(BytesIO(payload))
    assert len(reader.root_object["/AF"]) == 2
