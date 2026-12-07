"""M1 — the DOCTYPE policy is enforced by the parser, not by a byte scan.

``b"<!doctype" in payload.lower()`` only sees ASCII bytes.  A UTF-16 document
spells the same declaration with interleaved NULs, walks past the scan, and
reaches the XML parser.  ``forbid_dtd=True`` decodes first and refuses the DTD
for every encoding the parser accepts.
"""

from __future__ import annotations

import pytest

from src.services.e_invoice_import import (
    EInvoiceImportService,
    ImportUnsafeError,
    ImportUnsupportedError,
)

DOCTYPE = '<!DOCTYPE Invoice [<!ELEMENT Invoice EMPTY>]>'
UTF16_BOM = b"\xff\xfe"


def _utf16(text: str) -> bytes:
    # UTF-16-LE with a BOM, exactly what a Windows-generated XML file looks
    # like.  XML parsers detect the encoding from the first bytes.
    return UTF16_BOM + text.encode("utf-16-le")


@pytest.mark.parametrize(
    "payload",
    [
        # A DTD with no entity declaration: defusedxml 0.7.1 parses this
        # happily, so the old byte pre-check was the ONLY thing refusing it.
        _utf16('<?xml version="1.0"?>' + DOCTYPE + "<Invoice/>"),
        _utf16('<?xml version="1.0"?><!DOCTYPE Invoice><Invoice/>'),
        # With an entity, defusedxml refuses it too — but it must be named as
        # the policy refusal, not as a generic parse failure.
        _utf16(
            '<?xml version="1.0"?>'
            '<!DOCTYPE Invoice [<!ENTITY x "y">]><Invoice/>'
        ),
    ],
)
def test_a_utf16_doctype_is_refused_by_the_parser(payload: bytes) -> None:
    assert b"<!doctype" not in payload.lower()  # the old guard could not see it

    with pytest.raises(ImportUnsafeError) as raised:
        EInvoiceImportService.parse(payload)

    assert raised.value.code == "e_invoice_import_unsafe"


def test_an_ansi_doctype_is_still_refused() -> None:
    payload = b'<?xml version="1.0"?><!DOCTYPE Invoice><Invoice/>'

    with pytest.raises(ImportUnsafeError):
        EInvoiceImportService.parse(payload)


def test_the_policy_does_not_swallow_an_ordinary_parse_problem() -> None:
    """Not every malformed document is a DOCTYPE refusal."""
    with pytest.raises(ImportUnsupportedError):
        EInvoiceImportService.parse(b"<Invoice><x/></Invoice>")

    with pytest.raises(ImportUnsupportedError):
        EInvoiceImportService.parse(b"<not-xml")
