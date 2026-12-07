"""Round-4 input/DoS regressions (findings 5, 12, 16, 18 and 30).

Each test drives the real seam that was unbounded:

* the bug-report triage call is an outbound request, so it must receive the
  same redacted strings the row stores;
* the body-limit middleware must bound paths its table does not name;
* document extraction must bound input bytes, embedded-image count, image
  pixels and Tesseract wall-clock;
* supplier e-invoice numbers must be magnitude-checked before ``int()``;
* a transaction's posting list must have a hard upper bound.
"""

from __future__ import annotations

import base64
import json
import struct
import sys
import types
import uuid
import zlib
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from src.middleware.body_limit import (
    DEFAULT_MAX_BODY_BYTES,
    E_INVOICE_IMPORT_MAX_BYTES,
    E_INVOICE_IMPORT_PATH,
    MULTIPART_OVERHEAD_BYTES,
    ORCHESTRATOR_DOCUMENT_PATH,
    BodyLimitMiddleware,
)
from src.services import bug_report_service as bug_svc
from src.services import document_extract
from src.services.document_extract import (
    MAX_EXTRACT_BYTES,
    MAX_OCR_IMAGE_PIXELS,
    MAX_OCR_IMAGES,
    OCR_TIMEOUT_SECONDS,
    DocumentExtractError,
    extract_document_text,
)
from src.services.e_invoice_import import (
    MAX_IMPORT_LINES,
    EInvoiceImportService,
    ImportArithmeticError,
    ImportUnsupportedError,
    _decimal,
    _pence,
    _rate_bp,
)
from src.services.triage_service import TriageVerdict
from src.validators.transaction import (
    MAX_POSTINGS_PER_TRANSACTION,
    PostingCreate,
    TransactionCreate,
)

# A real 1x1 PNG, as used by the existing extraction tests.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _png_of(width: int, height: int) -> bytes:
    """A valid PNG header claiming ``width x height``, with negligible data.

    Pillow reads only the header on ``Image.open``; this lets the test cross
    the pixel cap without allocating a real 45-megapixel buffer.
    """

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b"\x00"))
        + chunk(b"IEND", b"")
    )


# ---------------------------------------------------------------------------
# 5 — the triage call receives the redacted copy, not the raw report
# ---------------------------------------------------------------------------


class _FakeDB:
    """Just enough AsyncSession for BugReportService.submit."""

    def __init__(self) -> None:
        self.added: list = []
        self.commits = 0

    def add(self, obj) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        return None

    async def execute(self, *args, **kwargs):
        raise AssertionError("queries must be stubbed in this test")


@pytest.mark.asyncio
async def test_triage_receives_the_redacted_notes_and_context() -> None:
    """JEV is external: credentials must be stripped before the call (M5)."""

    async def _not_limited(db, user_id):
        return False

    async def _no_duplicate(db, user_id, fp):
        return None

    triage = AsyncMock(
        return_value=TriageVerdict("quarantine", 0.98, "jev", "injection")
    )
    user = types.SimpleNamespace(id=uuid.uuid4(), email="owner@example.com")
    db = _FakeDB()
    notes = "Save failed. token: Bearer abcdef1234567890abcdef"
    context = {
        "console": [
            "POST /api/v1/bank failed — Authorization: Bearer zzzzzzzzzzzzzzzzzzzz"
        ],
        "account_number": "4111111111111111",
        "nested": {"cvv": "123", "route": "/bank"},
    }

    with patch.object(bug_svc, "_rate_limited", _not_limited), patch.object(
        bug_svc, "_recent_duplicate", _no_duplicate
    ), patch.object(bug_svc, "triage", triage):
        report = await bug_svc.submit(
            db, user=user, notes=notes, context=context
        )

    called_notes, called_context = triage.await_args.args
    flattened = json.dumps(called_context)

    assert "abcdef1234567890abcdef" not in called_notes
    assert "zzzzzzzzzzzzzzzzzzzz" not in flattened
    assert "4111111111111111" not in flattened
    assert called_context["account_number"] == "<redacted-financial>"
    assert called_context["nested"]["cvv"] == "<redacted-financial>"
    # The fallback sanitised context still carries the evidence the fix needs.
    assert called_context["nested"]["route"] == "/bank"

    # The stored row and the outbound payload are the same redacted copy.
    assert report.notes == called_notes
    assert report.context == called_context
    assert "4111111111111111" not in json.dumps(report.context)


# ---------------------------------------------------------------------------
# 12 — the body limit also covers paths the allowance table does not name
# ---------------------------------------------------------------------------


def _scope(path: str, *, content_length: int | None = None) -> dict[str, Any]:
    headers = []
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode()))
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("testclient", 50000),
    }


class _Transport:
    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self._messages = list(messages)
        self.reads = 0
        self.sent: list[dict[str, Any]] = []

    async def receive(self) -> dict[str, Any]:
        self.reads += 1
        if self._messages:
            return self._messages.pop(0)
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int | None:
        for message in self.sent:
            if message["type"] == "http.response.start":
                return message["status"]
        return None


class _BodyReader:
    def __init__(self) -> None:
        self.called = False
        self.completed = False
        self.received = 0

    async def __call__(self, scope, receive, send) -> None:
        self.called = True
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            if message["type"] != "http.request":
                continue
            self.received += len(message.get("body", b""))
            if not message.get("more_body"):
                self.completed = True
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send(
            {"type": "http.response.body", "body": str(self.received).encode()}
        )


@pytest.mark.asyncio
async def test_a_declared_oversized_json_body_is_refused_on_an_unlisted_path() -> None:
    """`/api/v1/tools/execute` used to be parsed with no bound at all."""
    app = _BodyReader()
    transport = _Transport([])
    middleware = BodyLimitMiddleware(app)

    await middleware(
        _scope(
            "/api/v1/tools/execute",
            content_length=DEFAULT_MAX_BODY_BYTES + MULTIPART_OVERHEAD_BYTES + 1,
        ),
        transport.receive,
        transport.send,
    )

    assert app.called is False
    assert transport.reads == 0
    assert transport.status == 413
    assert json.loads(
        next(m for m in transport.sent if m["type"] == "http.response.body")["body"]
    )["limit_bytes"] == DEFAULT_MAX_BODY_BYTES


@pytest.mark.asyncio
async def test_a_chunked_oversized_json_body_is_aborted_on_an_unlisted_path() -> None:
    """No Content-Length must not mean no limit."""
    app = _BodyReader()
    chunk = b"a" * (DEFAULT_MAX_BODY_BYTES // 2 + 1)
    transport = _Transport(
        [
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": True},
            {"type": "http.request", "body": chunk, "more_body": False},
        ]
    )
    middleware = BodyLimitMiddleware(app)

    await middleware(
        _scope("/api/v1/transactions/"), transport.receive, transport.send
    )

    assert transport.status == 413
    assert app.completed is False
    starts = [m for m in transport.sent if m["type"] == "http.response.start"]
    assert len(starts) == 1 and starts[0]["status"] == 413


@pytest.mark.asyncio
async def test_the_global_default_does_not_shrink_a_named_larger_allowance() -> None:
    """The document preview keeps its 10MB cap, above the global 2MB."""
    app = _BodyReader()
    body = b"a" * (DEFAULT_MAX_BODY_BYTES + 1)
    transport = _Transport(
        [{"type": "http.request", "body": body, "more_body": False}]
    )
    middleware = BodyLimitMiddleware(app)

    await middleware(
        _scope(ORCHESTRATOR_DOCUMENT_PATH, content_length=len(body)),
        transport.receive,
        transport.send,
    )

    assert transport.status == 200
    assert app.completed is True


@pytest.mark.asyncio
async def test_the_e_invoice_import_keeps_its_five_megabyte_allowance() -> None:
    """The importer accepts 5MB XML; the global JSON cap must not shrink it."""
    body = b"a" * (DEFAULT_MAX_BODY_BYTES + 1)
    assert len(body) < E_INVOICE_IMPORT_MAX_BYTES
    app = _BodyReader()
    transport = _Transport(
        [{"type": "http.request", "body": body, "more_body": False}]
    )
    middleware = BodyLimitMiddleware(app)

    await middleware(
        _scope(E_INVOICE_IMPORT_PATH, content_length=len(body)),
        transport.receive,
        transport.send,
    )

    assert transport.status == 200
    assert app.completed is True


def test_the_real_app_refuses_an_oversized_json_body() -> None:
    """The deployed middleware stack answers 413 before auth or routing."""
    from src.index import app

    body = (
        b'{"message":"'
        + b"a" * (DEFAULT_MAX_BODY_BYTES + MULTIPART_OVERHEAD_BYTES)
        + b'"}'
    )

    response = TestClient(app).post(
        "/api/v1/tools/execute",
        content=body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["type"] == "request_too_large"


# ---------------------------------------------------------------------------
# 16 — OCR is bounded in bytes, images, pixels and Tesseract wall-clock
# ---------------------------------------------------------------------------


def test_extraction_refuses_an_input_over_its_own_cap(monkeypatch) -> None:
    def _boom(data: bytes) -> str:  # pragma: no cover — must not run
        raise AssertionError("pdftotext must not see an over-cap payload")

    monkeypatch.setattr(document_extract, "_pdftotext", _boom)

    with pytest.raises(DocumentExtractError) as excinfo:
        extract_document_text("huge.pdf", b"0" * (MAX_EXTRACT_BYTES + 1))

    assert "refuses more than" in excinfo.value.message


def test_an_oversized_image_is_refused_before_ocr(monkeypatch) -> None:
    def _boom(*args, **kwargs):  # pragma: no cover — must not run
        raise AssertionError("OCR must not run for an oversized image")

    monkeypatch.setitem(
        sys.modules,
        "pytesseract",
        types.SimpleNamespace(image_to_string=_boom),
    )
    # 45MP: above our 40MP cap but below Pillow's ~89MP warning threshold.
    pixels = 9000 * 5000
    assert pixels > MAX_OCR_IMAGE_PIXELS
    assert pixels < 89_478_485

    with pytest.raises(DocumentExtractError) as excinfo:
        extract_document_text("bomb.png", _png_of(9000, 5000))

    assert "OCR refuses more than" in excinfo.value.message


def test_a_pdf_with_too_many_embedded_images_is_refused(monkeypatch) -> None:
    calls: list[str] = []

    def _fake_ocr(image, *args, **kwargs):
        calls.append("ocr")
        return "text"

    # 20 pages x 3 images = 60, above MAX_OCR_IMAGES (40).  MAX_OCR_PAGES
    # bounds only pages, which is why the per-page image count matters here.
    pages = [
        types.SimpleNamespace(
            images=[types.SimpleNamespace(data=TINY_PNG)] * 3
        )
        for _ in range(20)
    ]
    monkeypatch.setitem(
        sys.modules,
        "pypdf",
        types.SimpleNamespace(
            PdfReader=lambda stream: types.SimpleNamespace(pages=pages)
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "pytesseract",
        types.SimpleNamespace(image_to_string=_fake_ocr),
    )
    monkeypatch.setattr(document_extract, "_pdftotext", lambda data: "")

    with pytest.raises(DocumentExtractError) as excinfo:
        extract_document_text("many.pdf", b"%PDF-1.4 fake")

    assert f"more than {MAX_OCR_IMAGES}" in excinfo.value.message
    assert len(calls) == MAX_OCR_IMAGES


def test_tesseract_is_given_a_timeout(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []

    def _fake_ocr(image, *args, **kwargs):
        seen.append(kwargs)
        return "PAID 1.00"

    monkeypatch.setitem(
        sys.modules,
        "pytesseract",
        types.SimpleNamespace(image_to_string=_fake_ocr),
    )

    assert extract_document_text("receipt.png", TINY_PNG) == "PAID 1.00"
    assert seen[0]["timeout"] == float(OCR_TIMEOUT_SECONDS)


def test_ocr_stops_when_the_total_wall_clock_budget_is_spent(monkeypatch) -> None:
    """Even many fast calls cannot run past the request-wide OCR budget."""
    clock = {"now": 0.0}
    monkeypatch.setattr(
        document_extract.time, "monotonic", lambda: clock["now"]
    )

    def _slow_ocr(image, *args, **kwargs):
        clock["now"] += document_extract.OCR_TOTAL_TIMEOUT_SECONDS + 1
        return "text"

    pages = [
        types.SimpleNamespace(images=[types.SimpleNamespace(data=TINY_PNG)] * 2)
    ]
    monkeypatch.setitem(
        sys.modules,
        "pypdf",
        types.SimpleNamespace(
            PdfReader=lambda stream: types.SimpleNamespace(pages=pages)
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "pytesseract",
        types.SimpleNamespace(image_to_string=_slow_ocr),
    )
    monkeypatch.setattr(document_extract, "_pdftotext", lambda data: "")

    with pytest.raises(DocumentExtractError) as excinfo:
        extract_document_text("slow.pdf", b"%PDF-1.4 fake")

    assert "did not finish" in excinfo.value.message


# ---------------------------------------------------------------------------
# 18 — Decimal exponents are bounded before int() expands them
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("parse", "text"),
    [
        (_pence, "1E+1000000000"),
        (_decimal, "1E+1000000000"),
        (_rate_bp, "1E+1000000000"),
    ],
)
def test_a_huge_decimal_exponent_is_a_named_refusal(parse, text: str) -> None:
    """`Decimal('1E+1000000000')` is finite and integral — the old int() DoS."""
    with pytest.raises(ImportArithmeticError):
        parse(text, "field")


def test_an_absurdly_long_number_is_refused_before_decimal() -> None:
    with pytest.raises(ImportArithmeticError) as excinfo:
        _pence("9" * 5000, "line net")

    assert "longer than" in excinfo.value.message


def test_ordinary_supplier_numbers_still_parse() -> None:
    assert _pence("120.00", "line net") == 12000
    assert _pence("-0.05", "line net") == -5
    assert _decimal("2.5", "line quantity") == Decimal("2.5")
    assert _rate_bp("20") == 2000
    assert _rate_bp("0.5") == 50
    assert _rate_bp("") == 0


def test_a_supplier_document_over_the_posting_budget_is_refused_by_name() -> None:
    """The importer refuses before the journal validator's 500-posting cap.

    One posting per line plus VAT and creditor legs must fit
    ``MAX_POSTINGS_PER_TRANSACTION``; a longer document is a named 422, not
    an uncaught Pydantic error from deep inside the draft builder.
    """
    document = types.SimpleNamespace(
        lines=tuple(
            types.SimpleNamespace() for _ in range(MAX_IMPORT_LINES + 1)
        ),
        supplier_name="Supplier Ltd",
        currency="GBP",
    )

    with pytest.raises(ImportUnsupportedError) as excinfo:
        EInvoiceImportService._verify(document)

    assert "limited to" in excinfo.value.message
    assert str(MAX_IMPORT_LINES) in excinfo.value.message


# ---------------------------------------------------------------------------
# 30 — a transaction's posting list has a hard upper bound
# ---------------------------------------------------------------------------


def _balanced_postings(count: int) -> list[PostingCreate]:
    """``count`` postings that balance exactly (count must be even)."""
    assert count % 2 == 0
    half = count // 2
    return [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=1, credit_amount=0)
        for _ in range(half)
    ] + [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=0, credit_amount=1)
        for _ in range(half)
    ]


def test_an_invoice_sized_posting_list_is_accepted() -> None:
    """The invoice validator allows 200 lines plus VAT/debtor legs."""

    tx = TransactionCreate(
        description="204-leg journal",
        idempotency_key=uuid.uuid4(),
        postings=_balanced_postings(204),
    )

    assert len(tx.postings) == 204


def test_the_posting_cap_itself_is_accepted() -> None:
    tx = TransactionCreate(
        description="At the cap",
        idempotency_key=uuid.uuid4(),
        postings=_balanced_postings(MAX_POSTINGS_PER_TRANSACTION),
    )

    assert len(tx.postings) == MAX_POSTINGS_PER_TRANSACTION


def test_more_postings_than_the_cap_is_a_validation_error() -> None:
    # Raw dicts, first one deliberately invalid (both sides positive): the
    # list-length check must win before any PostingCreate is validated, so a
    # huge body is refused in O(1) rather than per-element work.
    raw = [
        {"account_id": str(uuid.uuid4()), "debit_amount": 1, "credit_amount": 1}
    ] + [
        {"account_id": str(uuid.uuid4()), "debit_amount": 1}
        for _ in range(10_000)
    ]

    with pytest.raises(ValidationError) as excinfo:
        TransactionCreate.model_validate(
            {
                "description": "Too many legs",
                "idempotency_key": str(uuid.uuid4()),
                "postings": raw,
            }
        )

    first = excinfo.value.errors()[0]
    assert first["type"] == "too_long"
    assert first["loc"] == ("postings",)


@pytest.mark.asyncio
async def test_a_realistic_migration_commit_is_not_refused_by_the_global_cap() -> None:
    """A 2.8MB cutover body is legal work, not a DoS.

    The global 2MiB JSON cap made every real batch commit a 413; the
    migration prefix carries its own allowance while the batch's row/leg
    bounds remain the authoritative limit.
    """
    app = _BodyReader()
    body = b"a" * 2_796_302
    transport = _Transport(
        [{"type": "http.request", "body": body, "more_body": False}]
    )
    middleware = BodyLimitMiddleware(app)

    await middleware(
        _scope(
            "/api/v1/migration/batches/11111111-1111-1111-1111-111111111111/commit",
            content_length=len(body),
        ),
        transport.receive,
        transport.send,
    )

    assert transport.status == 200
    assert app.called is True
    assert app.received == len(body)
