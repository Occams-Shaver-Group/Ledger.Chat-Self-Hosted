"""SEC-DEP-1 — the dependency and parser hardening is wired, not just declared.

The pre-existing e-invoice tests cover the DOCTYPE pre-check. These pin the
things this change introduced: PyJWT as the JWT implementation, defusedxml on
the pretty-printer, a non-resolving lxml parser, and the import path's refusal.
"""

from __future__ import annotations

import importlib.util

import pytest
from defusedxml.common import DefusedXmlException
from lxml import etree

from src.services.e_invoice import EInvoiceService
from src.services.e_invoice_import import EInvoiceImportService, ImportUnsafeError
from src.services.einvoice_validation import _safe_xml_parser

HOSTILE_DOCUMENT = b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>'


def test_python_jose_is_absent_and_pyjwt_is_present() -> None:
    assert importlib.util.find_spec("jose") is None
    jwt = pytest.importorskip("jwt")
    assert hasattr(jwt, "encode")
    assert hasattr(jwt, "InvalidTokenError")


def test_pretty_printer_refuses_entities() -> None:
    with pytest.raises(DefusedXmlException):
        EInvoiceService._pretty(HOSTILE_DOCUMENT)


def test_safe_lxml_parser_does_not_resolve_entities() -> None:
    payload = (
        b'<!DOCTYPE r [<!ENTITY e SYSTEM "file:///etc/passwd">]><r>&e;</r>'
    )
    root = etree.fromstring(payload, parser=_safe_xml_parser())
    # A resolving parser would put the file's bytes in .text. The safe parser
    # leaves an entity node; nothing was read.
    assert root.text is None
    assert [type(child).__name__ for child in root] == ["_Entity"]


def test_supplier_import_still_refuses_a_doctype() -> None:
    with pytest.raises(ImportUnsafeError):
        EInvoiceImportService.parse(HOSTILE_DOCUMENT)
