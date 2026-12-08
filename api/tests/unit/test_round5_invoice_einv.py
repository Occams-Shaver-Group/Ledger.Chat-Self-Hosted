"""Round-5 regressions — settlement scope, reference locks, e-invoice scope,
Saxon hardening, and the FX-rate schema boundary.

The findings these cover (KolegaDevSec round 5):

- ``f0339e3a`` — ``InvoiceService.get_settlement`` read an allocation by
  invoice id alone and ``settle_invoice`` accepted any invoice id, so a direct
  service/chat caller could read or settle another company's invoice.
- ``172c5831`` — invoice and credit-note references were MAX+1 (and COUNT+1)
  with no lock, so two concurrent approvals could allocate one number.
- ``2f1d440c`` — ``EInvoiceValidationService.validate`` assembled any invoice
  by id; the official dry-run echoed another company's document.
- ``6c45a8ef`` — the Schematron path handed raw bytes to Saxon's Xerces
  parser, bypassing the no-DTD/no-entity parser the XSD path uses.
- ``c985a61e`` — ``exchange_rate`` was a free-form string with only a length
  bound; negative/zero/NaN/Infinity/non-numeric values were accepted.
- ``38e943d4`` — reported ``postings`` as unbounded. FALSE POSITIVE: the field
  already carries ``max_length=MAX_POSTINGS_PER_TRANSACTION`` (2,000); the
  test below pins that cap as the line evidence.

The fakes are small sessions that answer one query, not mocks of the code
under test: the scope comparisons, the lock ordering and the XML policy all
run for real.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.models.invoice import Invoice, InvoiceSettlement
from src.routes import invoices as invoices_routes
from src.services import einvoice_validation
from src.services.e_invoice import EInvoiceNotFoundError, EInvoiceService
from src.services.einvoice_validation import (
    EInvoiceValidationService,
    OfficialValidation,
    UnsafeDocumentError,
    _hardened_xml_text,
)
from src.services.invoice_service import (
    INVOICE_REFERENCE_LOCK_KEY,
    InvoiceNotFoundError,
    InvoiceService,
)
from src.validators.transaction import (
    MAX_POSTINGS_PER_TRANSACTION,
    PostingCreate,
    TransactionCreate,
)

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 7)


# ---------------------------------------------------------------------------
# Small fakes
# ---------------------------------------------------------------------------


class _Dialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _Bind:
    def __init__(self, name: str) -> None:
        self.dialect = _Dialect(name)


class _Result:
    """One query's answer, in the shapes the service reads."""

    def __init__(self, value=None) -> None:
        self._value = value

    def scalar_one(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        return self

    def first(self):
        return self._value

    def all(self):
        if isinstance(self._value, list):
            return self._value
        return [] if self._value is None else [self._value]


class _RecordingSession:
    """Records every statement and answers with a fixed value."""

    def __init__(self, value=None, *, dialect: str = "postgresql") -> None:
        self._value = value
        self.bind = _Bind(dialect)
        self.calls: list[tuple[str, dict | None]] = []

    async def execute(self, stmt, params=None):
        sql = str(stmt)
        self.calls.append((sql, params))
        if "pg_advisory_xact_lock" in sql:
            return _Result()
        return _Result(self._value)


def _invoice(*, entity_id: uuid.UUID | None = ENTITY_A) -> Invoice:
    return Invoice(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        contact_id=uuid.uuid4(),
        entity_id=entity_id,
        status="sent",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 31),
        subtotal=10_000,
        vat_total=0,
        total=10_000,
        currency="GBP",
        created_at=NOW,
        updated_at=NOW,
        lines=[],
    )


def _settlement(invoice_id: uuid.UUID) -> InvoiceSettlement:
    return InvoiceSettlement(
        id=uuid.uuid4(),
        invoice_id=invoice_id,
        transaction_id=uuid.uuid4(),
        entity_id=ENTITY_A,
        amount_base=8_500,
        ar_base=8_400,
        fx_difference=100,
        settled_on=date(2026, 12, 5),
        created_at=NOW,
    )


# ---------------------------------------------------------------------------
# Finding f0339e3a — settlement reads and writes carry the entity scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_settlement_reads_only_through_the_scoped_invoice() -> None:
    """A scoped read joins the invoice and filters on its owner."""
    settlement = _settlement(uuid.uuid4())
    db = _RecordingSession(settlement)

    result = await InvoiceService.get_settlement(
        db, settlement.invoice_id, entity_id=ENTITY_B
    )

    assert result is not None
    assert result.fx_difference == 100
    sql = db.calls[0][0].lower()
    assert "join invoices" in sql, sql
    assert "invoices.entity_id" in sql, sql


@pytest.mark.asyncio
async def test_get_settlement_without_a_scope_keeps_the_legacy_read() -> None:
    """``entity_id=None`` is the historic unscoped read: no join, no filter."""
    settlement = _settlement(uuid.uuid4())
    db = _RecordingSession(settlement)

    result = await InvoiceService.get_settlement(db, settlement.invoice_id)

    assert result is not None
    sql = db.calls[0][0].lower()
    assert "join" not in sql, sql


@pytest.mark.asyncio
async def test_settling_a_foreign_invoice_raises_the_missing_invoice_error() -> None:
    """Company A cannot post a receipt against company B's invoice."""
    invoice = _invoice(entity_id=ENTITY_A)
    db = _RecordingSession(invoice)
    db.add = AsyncMock()
    db.commit = AsyncMock()

    with pytest.raises(InvoiceNotFoundError) as raised:
        await InvoiceService.settle_invoice(
            db, invoice.id, SimpleNamespace(), entity_id=ENTITY_B
        )

    # Same typed not-found (404) a missing id gets — never a 403 that
    # confirms the foreign row exists.
    assert raised.value.status_code == 404
    assert str(invoice.id) in raised.value.message
    # The ownership predicate rides on the locking SELECT: no foreign row is
    # even locked.
    assert "invoices.entity_id" in db.calls[0][0].lower()
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_settling_a_missing_invoice_is_the_same_error() -> None:
    db = _RecordingSession(None)
    invoice_id = uuid.uuid4()

    with pytest.raises(InvoiceNotFoundError) as raised:
        await InvoiceService.settle_invoice(
            db, invoice_id, SimpleNamespace(), entity_id=ENTITY_A
        )

    assert raised.value.status_code == 404


@pytest.mark.asyncio
async def test_the_settle_route_passes_the_resolved_scope(monkeypatch) -> None:
    sentinel = object()
    settling = AsyncMock(return_value=sentinel)
    monkeypatch.setattr(
        invoices_routes, "_resolve_scope", AsyncMock(return_value=ENTITY_A)
    )
    monkeypatch.setattr(invoices_routes, "_require_scoped_invoice", AsyncMock())
    monkeypatch.setattr(
        invoices_routes.InvoiceService, "settle_invoice", settling
    )

    result = await invoices_routes.settle_invoice(
        uuid.uuid4(),
        SimpleNamespace(),
        entity_id=None,
        current_user=SimpleNamespace(id=uuid.uuid4(), role="accountant"),
        db=object(),
    )

    assert result is sentinel
    assert settling.await_args.kwargs["entity_id"] == ENTITY_A


@pytest.mark.asyncio
async def test_the_settlement_read_route_passes_the_resolved_scope(
    monkeypatch,
) -> None:
    sentinel = object()
    reading = AsyncMock(return_value=sentinel)
    monkeypatch.setattr(
        invoices_routes, "_resolve_scope", AsyncMock(return_value=ENTITY_A)
    )
    monkeypatch.setattr(invoices_routes, "_require_scoped_invoice", AsyncMock())
    monkeypatch.setattr(invoices_routes.InvoiceService, "get_settlement", reading)

    result = await invoices_routes.get_settlement(
        uuid.uuid4(), entity_id=None, db=object()
    )

    assert result is sentinel
    assert reading.await_args.kwargs["entity_id"] == ENTITY_A


# ---------------------------------------------------------------------------
# Finding 172c5831 — reference MAX+1 is serialised by the advisory lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invoice_reference_takes_the_advisory_lock_before_the_max_read() -> None:
    db = _RecordingSession(4)

    reference = await InvoiceService._generate_inv_reference(
        db, date(2026, 7, 1)
    )

    assert reference == "INV-2026-0005"
    assert len(db.calls) == 2, db.calls
    lock_sql, lock_params = db.calls[0]
    assert "pg_advisory_xact_lock" in lock_sql
    assert lock_params == {"key": INVOICE_REFERENCE_LOCK_KEY + 2026}
    max_sql, _ = db.calls[1]
    assert "FROM invoices" in max_sql
    assert "max(" in max_sql.lower()


@pytest.mark.asyncio
async def test_credit_note_reference_uses_max_plus_one_and_locks() -> None:
    """COUNT+1 reused a live number after a deletion; MAX+1 cannot."""
    year = datetime.now(timezone.utc).year
    db = _RecordingSession(7)

    reference = await InvoiceService._generate_cn_reference(db)

    assert reference == f"CN-{year}-0008"
    assert len(db.calls) == 2, db.calls
    assert "pg_advisory_xact_lock" in db.calls[0][0]
    assert db.calls[0][1] == {"key": INVOICE_REFERENCE_LOCK_KEY + year}
    assert "FROM credit_notes" in db.calls[1][0]
    assert "count(" not in db.calls[1][0].lower()


@pytest.mark.asyncio
async def test_the_reference_lock_is_skipped_on_a_non_postgres_backend() -> None:
    """SQLite is single-writer; the unique index remains the backstop."""
    db = _RecordingSession(9, dialect="sqlite")

    reference = await InvoiceService._generate_inv_reference(
        db, date(2026, 2, 1)
    )

    assert reference == "INV-2026-0010"
    assert len(db.calls) == 1, db.calls
    assert "pg_advisory_xact_lock" not in db.calls[0][0]


# ---------------------------------------------------------------------------
# Finding 2f1d440c — the official validator is entity-scoped
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_validation_service_passes_the_scope_to_assemble(
    monkeypatch,
) -> None:
    seen: dict[str, object] = {}
    report = OfficialValidation(status="pass", syntax="cii", profile="en16931")

    async def fake_assemble(db, invoice_id, *, profile="en16931", entity_id=None):
        seen["entity_id"] = entity_id
        return SimpleNamespace()

    monkeypatch.setattr(EInvoiceService, "assemble", fake_assemble)
    monkeypatch.setattr(
        EInvoiceService, "render", lambda document, syntax: b"<x/>"
    )
    monkeypatch.setattr(
        EInvoiceValidationService,
        "validate_payload",
        lambda payload, *, syntax, profile="en16931": report,
    )

    result = await EInvoiceValidationService.validate(
        object(), uuid.uuid4(), entity_id=ENTITY_A
    )

    assert seen["entity_id"] == ENTITY_A
    assert result is report


@pytest.mark.asyncio
async def test_a_foreign_invoice_is_not_found_by_the_validation_service() -> None:
    """The read carries the scope, so another company's invoice is a 404."""
    invoice = _invoice(entity_id=ENTITY_A)
    db = _RecordingSession(invoice)

    with pytest.raises(EInvoiceNotFoundError):
        await EInvoiceValidationService.validate(
            db, invoice.id, entity_id=ENTITY_B
        )

    sql = db.calls[0][0].lower()
    assert "invoices.entity_id" in sql, sql


@pytest.mark.asyncio
async def test_the_einvoice_dry_run_route_passes_the_resolved_scope(
    monkeypatch,
) -> None:
    document = SimpleNamespace(
        number="INV-2026-0001",
        line_total=10_000,
        tax_total=0,
        grand_total=10_000,
    )
    official = AsyncMock(
        return_value=OfficialValidation(
            status="pass", syntax="ubl", profile="en16931"
        )
    )
    monkeypatch.setattr(
        invoices_routes, "_resolve_scope", AsyncMock(return_value=ENTITY_A)
    )
    monkeypatch.setattr(invoices_routes, "_require_scoped_invoice", AsyncMock())
    monkeypatch.setattr(
        invoices_routes.EInvoiceService,
        "validate_only",
        AsyncMock(return_value=(document, [])),
    )
    # The route imports the class inside the function, so patch the class
    # itself rather than a module attribute that does not exist there.
    monkeypatch.setattr(EInvoiceValidationService, "validate", official)

    response = await invoices_routes.generate_e_invoice(
        uuid.uuid4(),
        format="ubl",
        profile="en16931",
        pretty=False,
        dry_run=True,
        entity_id=None,
        db=object(),
    )

    assert response.status_code == 200
    assert official.await_args.kwargs["entity_id"] == ENTITY_A


# ---------------------------------------------------------------------------
# Finding 6c45a8ef — Saxon never sees a DOCTYPE/entity payload
# ---------------------------------------------------------------------------


class _SaxonNode:
    pass


class _RecordingProcessor:
    def __init__(self) -> None:
        self.parsed: list[str] = []

    def parse_xml(self, *, xml_text: str):
        self.parsed.append(xml_text)
        return _SaxonNode()


class _FakeExecutable:
    def __init__(self, svrl: str = "") -> None:
        self.svrl = svrl
        self.nodes: list[object] = []

    def transform_to_string(self, *, xdm_node):
        self.nodes.append(xdm_node)
        return self.svrl


SVRL_CLEAN = (
    '<svrl:schematron-output xmlns:svrl="http://purl.oclc.org/dsdl/svrl">'
    "</svrl:schematron-output>"
)

BILLION_LAUGHS = (
    b'<?xml version="1.0"?>'
    b'<!DOCTYPE lolz [<!ENTITY lol "lol">'
    b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;">]>'
    b"<lolz>&lol2;</lolz>"
)
EXTERNAL_ENTITY = (
    b'<?xml version="1.0"?>'
    b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
    b"<foo>&xxe;</foo>"
)


@pytest.mark.parametrize("payload", [BILLION_LAUGHS, EXTERNAL_ENTITY])
def test_a_dtd_payload_is_refused_before_saxon_parses_it(
    monkeypatch, payload: bytes
) -> None:
    processor = _RecordingProcessor()
    executable = _FakeExecutable(SVRL_CLEAN)
    monkeypatch.setattr(
        einvoice_validation,
        "_saxon_executable",
        lambda syntax: (processor, executable),
    )

    report = EInvoiceValidationService._schematron(payload, "cii")

    assert report["status"] == "fail"
    assert "DOCTYPE" in report["violations"][0]["message"]
    # Saxon's parser was never handed the document.
    assert processor.parsed == []


def test_a_clean_document_reaches_saxon_as_the_sanitised_serialisation(
    monkeypatch,
) -> None:
    processor = _RecordingProcessor()
    executable = _FakeExecutable(SVRL_CLEAN)
    monkeypatch.setattr(
        einvoice_validation,
        "_saxon_executable",
        lambda syntax: (processor, executable),
    )
    payload = (
        b'<?xml version="1.0"?>'
        b'<rsm:CrossIndustryInvoice xmlns:rsm="urn:x"><a>1</a>'
        b"</rsm:CrossIndustryInvoice>"
    )

    report = EInvoiceValidationService._schematron(payload, "cii")

    assert report["status"] == "pass"
    assert len(processor.parsed) == 1
    handed = processor.parsed[0]
    assert handed.lstrip().startswith("<?xml")
    assert "DOCTYPE" not in handed
    # The namespace prefix survives the round-trip (Saxon XPath depends on it).
    assert 'rsm:CrossIndustryInvoice' in handed


def test_the_hardened_parser_refuses_a_dtd_and_keeps_ordinary_xml() -> None:
    with pytest.raises(UnsafeDocumentError):
        _hardened_xml_text(BILLION_LAUGHS)
    with pytest.raises(UnsafeDocumentError):
        _hardened_xml_text(EXTERNAL_ENTITY)

    text = _hardened_xml_text(b"<invoice><total>10</total></invoice>")
    assert "<total>10</total>" in text


# ---------------------------------------------------------------------------
# Finding c985a61e — exchange_rate is validated where the schema is built
# ---------------------------------------------------------------------------


def _transaction(exchange_rate: str | None) -> TransactionCreate:
    return TransactionCreate(
        description="EUR supplier bill",
        currency="EUR",
        exchange_rate=exchange_rate,
        effective_date=TODAY,
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(account_id=uuid.uuid4(), debit_amount=1000),
            PostingCreate(account_id=uuid.uuid4(), credit_amount=1000),
        ],
    )


@pytest.mark.parametrize(
    "rate",
    ["0", "-0.85", "NaN", "Infinity", "-Infinity", "1e999", "junk", ""],
)
def test_an_unusable_exchange_rate_is_refused_by_the_schema(rate: str) -> None:
    with pytest.raises(ValidationError) as raised:
        _transaction(rate)
    # The refusal is the shared FX parser's, not a second inconsistent rule.
    assert raised.value.errors()[0]["type"] == "value_error"


def test_a_usable_exchange_rate_and_none_still_pass() -> None:
    assert _transaction("0.85").exchange_rate == "0.85"
    assert _transaction(None).exchange_rate is None


# ---------------------------------------------------------------------------
# Finding 38e943d4 — FALSE POSITIVE: postings is already capped
# ---------------------------------------------------------------------------


def test_postings_still_carry_the_2000_line_cap() -> None:
    field = TransactionCreate.model_fields["postings"]
    caps = [
        getattr(meta, "max_length", None) for meta in field.metadata
    ]
    assert MAX_POSTINGS_PER_TRANSACTION == 2000
    assert MAX_POSTINGS_PER_TRANSACTION in caps, field.metadata
