"""Regression tests for document content-type sniffing.

The upload path used to trust the client's declared ``content_type``, so a
caller could store an arbitrary payload as a PDF/JPEG and have the extractor
trust the label.  The bytes now decide; a mismatch is a 422.
"""

from __future__ import annotations

import pytest

from src.services.document_service import (
    DocumentContentMismatchError,
    DocumentService,
)

PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 8
XML = b'<?xml version="1.0" encoding="UTF-8"?><Invoice/>'


@pytest.mark.parametrize(
    ("content", "declared"),
    [
        (PDF, "application/pdf"),
        (PNG, "image/png"),
        (JPEG, "image/jpeg"),
        (XML, "application/xml"),
    ],
)
def test_matching_magic_bytes_are_accepted(content: bytes, declared: str) -> None:
    DocumentService._verify_content(content, declared)


@pytest.mark.parametrize(
    ("content", "declared"),
    [
        (b"<script>alert(1)</script>", "application/pdf"),
        (PDF, "image/png"),
        (PNG, "application/pdf"),
        (b"plain text", "application/xml"),
    ],
)
def test_mismatched_or_unknown_bytes_are_refused(
    content: bytes, declared: str
) -> None:
    with pytest.raises(DocumentContentMismatchError) as exc:
        DocumentService._verify_content(content, declared)
    assert exc.value.status_code == 422


def test_sniffing_reports_the_type_from_the_bytes() -> None:
    assert DocumentService._sniff_content_type(PDF) == "application/pdf"
    assert DocumentService._sniff_content_type(PNG) == "image/png"
    assert DocumentService._sniff_content_type(JPEG) == "image/jpeg"
    assert DocumentService._sniff_content_type(XML) == "application/xml"
    assert DocumentService._sniff_content_type(b"not a document") is None
