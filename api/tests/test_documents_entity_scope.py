"""P9 — a document is one company's row, not a tenant-wide upload.

The owner reversed T7 §5's decision (``docs/contracts/T7-trust-boundary.md``):
documents must be attributable.  ``test_tenancy_trust_boundary.py`` proves the
armed ``enforce`` behaviour through the real routes; this file proves the
service-level rules that behaviour rests on:

* upload/store refuse (422 ``document_entity_required``) when no entity can be
  named, instead of writing an unattributed row;
* a stored document carries exactly one entity, derived from the argument, the
  bound request scope, or the linked invoice's own row;
* deduplication is per entity: identical bytes uploaded by two companies are
  two rows, and neither can read the other's.

The database is SQLite with the documents table spelled out (Postgres UUID and
JSONB types cannot be created by SQLite); the ORM model and the T3 listener are
the shipping ones, so the cross-entity reads below are filtered by the real
mechanism rather than by a predicate this test wrote.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.document import Document
from src.services.document_service import (
    DocumentEntityRequiredError,
    DocumentService,
)
from src.tenancy.scope_enforcement import entity_scope

_DOCUMENTS_DDL = """
CREATE TABLE IF NOT EXISTS documents (
    id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
    entity_id CHAR(36),
    filename VARCHAR(255) NOT NULL,
    content_type VARCHAR(127) NOT NULL,
    file_size INTEGER NOT NULL,
    minio_key VARCHAR(512) NOT NULL,
    content BLOB,
    content_sha256 VARCHAR(64),
    transaction_id CHAR(36),
    invoice_id CHAR(36),
    status VARCHAR(20) NOT NULL DEFAULT 'uploaded',
    extraction_data TEXT,
    confidence_score FLOAT,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()


async def _documents_session() -> AsyncSession:
    """A real async session over an empty (but shaped) documents table."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        await conn.execute(text(_DOCUMENTS_DDL))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return factory()


async def _count_rows(db: AsyncSession) -> int:
    """Count rows without the ORM: this is the storage truth, not a scoped read."""
    return (await db.execute(text("SELECT count(*) FROM documents"))).scalar_one()


class _NoRow:
    """A result that finds no existing document."""

    def scalar_one_or_none(self):
        return None


class _InvoiceLinkedSession:
    """A session just rich enough for the invoice-derivation branch.

    The rule under test is how ``store_document`` resolves its scope; the
    invoice table itself is not the subject, and a real Invoice row would need
    the whole Postgres-shaped invoices schema.  ``get`` returns the same fact
    the identity map would (the invoice the caller already holds).
    """

    def __init__(self, invoice_entity) -> None:
        self.invoice_entity = invoice_entity
        self.get_calls: list[tuple[object, object]] = []
        self.added: list[Document] = []

    async def get(self, model, identifier):
        self.get_calls.append((model, identifier))
        return SimpleNamespace(entity_id=self.invoice_entity)

    async def execute(self, statement):
        return _NoRow()

    def add(self, obj: Document) -> None:
        obj.id = uuid.uuid4()
        self.added.append(obj)

    async def commit(self) -> None:
        ...

    async def refresh(self, obj: Document) -> None:
        ...

    async def flush(self) -> None:
        ...


# ---------------------------------------------------------------------------
# The refusal
# ---------------------------------------------------------------------------


async def test_store_document_refuses_without_an_entity(monkeypatch) -> None:
    """No argument, no bound scope, no invoice: 422, and nothing is written."""
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    db = await _documents_session()
    try:
        with pytest.raises(DocumentEntityRequiredError) as exc:
            await DocumentService.store_document(
                db, b"%PDF-1.4 unattributed", "bill.pdf", "application/pdf"
            )
        assert exc.value.status_code == 422
        assert exc.value.error_type == "document_entity_required"
        assert await _count_rows(db) == 0
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Deriving the scope from the invoice
# ---------------------------------------------------------------------------


async def test_store_document_derives_the_entity_from_the_invoice() -> None:
    """An invoice-linked archive is attributed to the invoice's company.

    This is the ``send_invoice`` path, which this slice may not modify: it
    passes only ``invoice_id``, so the service reads the invoice row's own
    ``entity_id``.  The caller already holds the invoice, so on a real session
    ``db.get`` answers from the identity map — a fact, not a second query.
    """
    invoice = _InvoiceLinkedSession(ENTITY_A)
    invoice_id = uuid.uuid4()

    stored = await DocumentService.store_document(
        invoice,
        b"%PDF-1.4 the sent copy",
        "invoice-INV-1.pdf",
        "application/pdf",
        invoice_id=invoice_id,
    )

    assert stored.entity_id == ENTITY_A
    assert stored.invoice_id == invoice_id
    assert len(invoice.added) == 1


async def test_an_explicit_entity_wins_over_the_invoice_lookup() -> None:
    """The caller that already knows the entity does not trigger a lookup."""
    invoice = _InvoiceLinkedSession(ENTITY_B)

    stored = await DocumentService.store_document(
        invoice,
        b"%PDF-1.4 explicit",
        "bill.pdf",
        "application/pdf",
        invoice_id=uuid.uuid4(),
        entity_id=ENTITY_A,
    )

    assert stored.entity_id == ENTITY_A
    assert invoice.get_calls == []


async def test_a_null_invoice_entity_stores_a_null_document() -> None:
    """The legacy/global book is a legitimate scope, not a missing attribution.

    A NULL invoice (self-hosted's global book) archives a NULL document.  The
    alternative — guessing the single active entity — is exactly what the
    migration refuses to do, and the same rule holds at creation time.
    """
    invoice = _InvoiceLinkedSession(None)

    stored = await DocumentService.store_document(
        invoice,
        b"%PDF-1.4 global book",
        "bill.pdf",
        "application/pdf",
        invoice_id=uuid.uuid4(),
    )

    assert stored.entity_id is None


# ---------------------------------------------------------------------------
# Per-entity deduplication and bounded reads
# ---------------------------------------------------------------------------


async def test_identical_bytes_in_two_entities_are_two_rows(monkeypatch) -> None:
    """The digest addresses the blob; the entity is part of the document key.

    Two companies uploading byte-identical invoices each own a row.  Collapsing
    them into one (as a tenant-wide digest lookup would) would serve the first
    company's document to the second, and attaching the second's invoice would
    steal the first's link.  Inside one company the old reuse still holds.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    db = await _documents_session()
    payload = b"%PDF-1.4 identical bytes, two companies"
    try:
        with entity_scope(ENTITY_A):
            first = await DocumentService.store_document(
                db, payload, "bill.pdf", "application/pdf"
            )
        with entity_scope(ENTITY_B):
            second = await DocumentService.store_document(
                db, payload, "bill.pdf", "application/pdf"
            )
        with entity_scope(ENTITY_A):
            reused = await DocumentService.store_document(
                db, payload, "bill.pdf", "application/pdf"
            )

        assert first.id != second.id
        assert reused.id == first.id, "one entity's second upload reuses its row"
        assert first.content_sha256 == second.content_sha256
        assert await _count_rows(db) == 2

        # The loader is the scoping mechanism: A cannot see B's row.
        with entity_scope(ENTITY_A):
            assert await DocumentService.get_document(db, first.id) is not None
            assert await DocumentService.get_document(db, second.id) is None
        with entity_scope(ENTITY_B):
            assert await DocumentService.get_document(db, first.id) is None
            assert await DocumentService.get_document(db, second.id) is not None
    finally:
        await db.close()
