"""F64-2d — the official EN 16931 artefacts against the generated documents.

XSD and Schematron are the vendored official ones. The test that matters is
`test_the_representative_invoice_passes_both_official_layers`: a generated
CII and UBL document produce **zero** failed assertions.
"""

from __future__ import annotations

import pytest

from src.services.einvoice_validation import (
    ARTEFACTS,
    MAX_VALIDATION_BYTES,
    EInvoiceValidationService,
    ValidationArtefactError,
    _verify_artefacts,
)
from src.services.e_invoice import EInvoiceService
from tests.unit.test_e_invoice import _build, _invoice


async def _payloads() -> tuple[bytes, bytes]:
    # No transfer means code: an invoice that says "credit transfer" must also
    # carry an account identifier (CII-SR-470 / BR-61), which this ledger does
    # not model yet — a documented limit, reported by the validator.
    document = await _build(_invoice(payment_means_code=None))
    return (
        EInvoiceService.to_cii(document),
        EInvoiceService.to_ubl(document),
    )


def test_an_oversized_document_is_refused_before_the_artefacts_run() -> None:
    """The size cap is checked before the XSD/Schematron work."""
    report = EInvoiceValidationService.validate_payload(
        b"x" * (MAX_VALIDATION_BYTES + 1), syntax="cii"
    )
    assert report.status == "fail"
    assert "size limit" in report.xsd["errors"][0]["message"]


def test_every_artefact_matches_its_pinned_digest() -> None:
    _verify_artefacts()
    lines = [
        line
        for line in (ARTEFACTS / "SHA256SUMS").read_text().splitlines()
        if line.strip()
    ]
    files = [
        path
        for path in ARTEFACTS.rglob("*")
        if path.is_file()
        and path.name not in {"SHA256SUMS", "PROVENANCE.md"}
    ]
    assert len(lines) == len(files)


@pytest.mark.asyncio
async def test_the_representative_invoice_passes_both_official_layers() -> None:
    cii, ubl = await _payloads()

    cii_report = EInvoiceValidationService.validate_payload(cii, syntax="cii")
    ubl_report = EInvoiceValidationService.validate_payload(ubl, syntax="ubl")

    assert cii_report.xsd["status"] == "pass", cii_report.xsd["errors"][:3]
    assert ubl_report.xsd["status"] == "pass", ubl_report.xsd["errors"][:3]
    assert cii_report.schematron["violations"] == []
    assert ubl_report.schematron["violations"] == []
    assert cii_report.status == ubl_report.status == "pass"
    assert cii_report.valid is True


@pytest.mark.asyncio
async def test_a_bad_country_code_is_refused_by_the_schematron() -> None:
    cii, _ = await _payloads()
    broken = cii.replace(b">GB<", b">ZZ<")

    report = EInvoiceValidationService.validate_payload(broken, syntax="cii")

    assert report.status == "fail"
    rules = {v["rule"] for v in report.schematron["violations"]}
    assert "BR-CL-14" in rules


@pytest.mark.asyncio
async def test_a_missing_saxon_engine_is_unverified_not_a_pass(monkeypatch) -> None:
    from src.services import einvoice_validation

    def _unavailable(syntax: str):
        raise ImportError("saxonnche is not installed")

    monkeypatch.setattr(einvoice_validation, "_saxon_executable", _unavailable)
    cii, _ = await _payloads()

    report = EInvoiceValidationService.validate_payload(cii, syntax="cii")

    assert report.xsd["status"] == "pass"
    assert report.schematron["status"] == "unavailable"
    assert report.status == "unverified"
    assert report.valid is None


def test_an_unknown_syntax_has_no_vendored_artefact() -> None:
    with pytest.raises(ValidationArtefactError):
        EInvoiceValidationService.validate_payload(b"<x/>", syntax="peppol")


@pytest.mark.asyncio
async def test_an_invalid_python_rule_still_answers_a_report() -> None:
    """dry_run must diagnose, not 422: the official layers run on the
    assembled document even when the Python gate would refuse it."""
    from unittest.mock import patch

    from tests.unit.test_e_invoice import ENTITY_ID, _db

    invoice = _invoice(payment_means_code="99")
    with patch(
        "src.services.invoice_service.InvoiceService._invoice_entity_scope",
        return_value=ENTITY_ID,
    ):
        report = await EInvoiceValidationService.validate(
            _db(invoice), invoice.id, syntax="cii"
        )
    assert report.status in {"pass", "fail"}
    assert report.xsd["status"] in {"pass", "fail"}
