"""F64-2d — the offline PDF/A-3 structural audit."""

from __future__ import annotations

from datetime import date
from io import BytesIO

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject

from src.services.factur_x import FacturXService, audit

CII = b"<?xml version='1.0'?><rsm:CrossIndustryInvoice/>"


def _source(*, with_output_intent: bool = False) -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    if with_output_intent:
        writer.root_object[NameObject("/OutputIntents")] = ArrayObject(
            [DictionaryObject()]
        )
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def test_a_hybrid_without_an_output_intent_is_structure_fail() -> None:
    hybrid = FacturXService._embed(_source(), CII, "INV-1", date(2026, 1, 5))

    result = audit(hybrid)

    checks = result["checks"]
    assert checks["header_1_7"] is True
    assert checks["xmp_present"] is True
    assert checks["pdfaid_3b"] is True
    assert checks["fx_fields"] is True
    assert checks["af_entry"] is True
    assert checks["uf_entry"] is True
    assert checks["subtype_xml"] is True
    assert checks["embedded_file"] is True
    # WeasyPrint emits no ICC output intent; the audit says so instead of
    # claiming PDF/A-3.
    assert checks["output_intent"] is False
    assert result["status"] == "structure-fail"
    assert result["conformance"] == "unverified"


def test_a_hybrid_with_an_output_intent_passes_the_structure() -> None:
    hybrid = FacturXService._embed(
        _source(with_output_intent=True), CII, "INV-1", date(2026, 1, 5)
    )

    result = audit(hybrid)

    assert result["status"] == "structure-pass"
    assert result["conformance"] == "unverified"


def test_stripping_the_xmp_names_the_failing_check() -> None:
    hybrid = FacturXService._embed(_source(), CII, "INV-1", date(2026, 1, 5))
    reader = PdfReader(BytesIO(hybrid))
    writer = PdfWriter(clone_from=reader)
    writer.root_object.pop("/Metadata", None)
    buffer = BytesIO()
    writer.write(buffer)

    result = audit(buffer.getvalue())

    assert result["status"] == "structure-fail"
    assert result["checks"]["xmp_present"] is False
    assert result["checks"]["pdfaid_3b"] is False


def test_a_non_pdf_is_reported_not_raised() -> None:
    result = audit(b"not a pdf")

    assert result["status"] == "structure-fail"
    assert result["checks"] == {"readable": False}


def test_a_broken_structure_is_reported_not_raised(monkeypatch) -> None:
    from src.services import factur_x as module

    def _explode(payload):
        raise AttributeError("undefined indirect resource")

    monkeypatch.setattr(module, "_audit", _explode)

    result = module.audit(b"%PDF-1.7")
    assert result["status"] == "structure-fail"
    assert "could not" in result["reason"] or "failed" in result["reason"]
