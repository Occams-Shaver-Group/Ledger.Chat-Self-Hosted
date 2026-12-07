"""Regression tests for Kolega H8 — documents belong to a company's book.

At HEAD ``Document`` had no ``entity_id`` and list/get/download filtered only
by status or id, so any authenticated caller could read every company's
receipts and archived invoice copies.  ``link_document`` also attached a
document to any transaction id without comparing books.
"""

from __future__ import annotations

import hashlib
import importlib.util
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy.dialects.postgresql import UUID as PGUUID

from src.models.document import Document
from src.models.transaction import Transaction
from src.routes.documents import upload_document as upload_document_route
from src.services.document_service import (
    DocumentNotFoundError,
    DocumentService,
    DocumentServiceError,
)
from src.validators.document import DocumentResponse

ENTITY_A = uuid.uuid4()
ENTITY_B = uuid.uuid4()
NOW = datetime(2026, 12, 6, 12, 0, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _skip_magic_byte_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests exercise book scoping, not the content sniffer."""
    monkeypatch.setattr(
        DocumentService,
        "_verify_content",
        classmethod(lambda cls, content, content_type: None),
    )
VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _result_one(value: object) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def _list_result() -> MagicMock:
    result = MagicMock()
    result.scalar.return_value = 0
    result.scalars.return_value.all.return_value = []
    return result


def _document(
    *,
    entity_id: uuid.UUID | None,
    content_sha256: str | None = None,
    transaction_id: uuid.UUID | None = None,
    invoice_id: uuid.UUID | None = None,
) -> Document:
    return Document(
        id=uuid.uuid4(),
        entity_id=entity_id,
        filename="receipt.pdf",
        content_type="application/pdf",
        file_size=4,
        minio_key="documents/deadbeef",
        content=b"data",
        content_sha256=content_sha256,
        status="uploaded",
        transaction_id=transaction_id,
        invoice_id=invoice_id,
        created_at=NOW,
        updated_at=NOW,
    )


def _ledger_transaction(entity_id: uuid.UUID | None) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0001",
        description="Draft",
        currency="GBP",
        status="draft",
        total_amount=400,
        effective_date=date(2026, 6, 15),
        entity_id=entity_id,
        created_at=NOW,
        updated_at=NOW,
    )


def _response() -> DocumentResponse:
    return DocumentResponse(
        id=uuid.uuid4(),
        filename="receipt.pdf",
        content_type="application/pdf",
        file_size=4,
        minio_key="documents/deadbeef",
        status="uploaded",
        created_at=NOW,
        updated_at=NOW,
    )


# ---------------------------------------------------------------------------
# Listing / reading / downloading
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_list_documents_filters_by_entity() -> None:
    """The listing (and its count) must carry the company predicate.

    At HEAD there was no scope argument and the query filtered only by
    status, so every company's documents were returned.
    """
    db = AsyncMock()
    db.execute.return_value = _list_result()

    items, total = await DocumentService.list_documents(
        db, entity_id=ENTITY_A
    )

    assert items == [] and total == 0
    statements = [str(call.args[0]) for call in db.execute.call_args_list]
    assert statements, "expected the listing and its count to run"
    assert all("documents.entity_id" in stmt for stmt in statements)


@pytest.mark.asyncio
async def test_list_documents_without_a_scope_reads_only_the_legacy_book() -> None:
    """An omitted scope is the NULL book, never every company's documents.

    At HEAD ``entity_id=None`` meant "no predicate at all", so a client that
    forgot the company listed the whole deployment.
    """
    db = AsyncMock()
    db.execute.return_value = _list_result()

    await DocumentService.list_documents(db)

    statements = [str(call.args[0]) for call in db.execute.call_args_list]
    assert statements
    assert all("documents.entity_id IS NULL" in stmt for stmt in statements)


@pytest.mark.asyncio
async def test_get_document_without_a_scope_refuses_an_entitys_row() -> None:
    """The same id, unscoped, must not expose a company's document."""
    document = _document(entity_id=ENTITY_B)
    db = AsyncMock()
    db.execute.return_value = _result_one(document)

    assert await DocumentService.get_document(db, document.id) is None
    assert await DocumentService.get_document_raw(db, document.id) is None


@pytest.mark.asyncio
async def test_get_document_refuses_another_entitys_row() -> None:
    """An id from another book is indistinguishable from a missing id."""
    document = _document(entity_id=ENTITY_B)
    db = AsyncMock()
    db.execute.return_value = _result_one(document)

    assert (
        await DocumentService.get_document(db, document.id, entity_id=ENTITY_A)
        is None
    )

    # ... and the same id IS readable inside its own book.
    assert (
        await DocumentService.get_document(db, document.id, entity_id=ENTITY_B)
        is not None
    )
    statements = [str(call.args[0]) for call in db.execute.call_args_list]
    assert all("documents.entity_id" in stmt for stmt in statements)


@pytest.mark.asyncio
async def test_get_document_raw_refuses_another_entitys_row() -> None:
    """Download metadata must be scoped too, not just the JSON listing."""
    document = _document(entity_id=ENTITY_B)
    db = AsyncMock()
    db.execute.return_value = _result_one(document)

    assert (
        await DocumentService.get_document_raw(
            db, document.id, entity_id=ENTITY_A
        )
        is None
    )
    assert (
        await DocumentService.get_document_raw(
            db, document.id, entity_id=ENTITY_B
        )
        is document
    )


# ---------------------------------------------------------------------------
# Extraction / review
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_extract_data_refuses_another_entitys_document() -> None:
    """Triggering extraction returns the extracted data; it is a read."""
    document = _document(entity_id=ENTITY_B)
    db = AsyncMock()
    db.execute.return_value = _result_one(document)

    with pytest.raises(DocumentNotFoundError):
        await DocumentService.extract_data(
            db, document.id, entity_id=ENTITY_A
        )


@pytest.mark.asyncio
async def test_confirm_extraction_refuses_another_entitys_document() -> None:
    """Reviewing (mutating) another book's document must be refused."""
    document = _document(entity_id=ENTITY_B)
    db = AsyncMock()
    db.commit = AsyncMock()
    db.execute.return_value = _result_one(document)

    with pytest.raises(DocumentNotFoundError):
        await DocumentService.confirm_extraction(
            db, document.id, entity_id=ENTITY_A
        )

    db.commit.assert_not_called()


# ---------------------------------------------------------------------------
# Stamping on upload / store
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upload_document_stamps_the_selected_entity() -> None:
    """An uploaded document is born in the caller's book (Kolega H8)."""
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.get.return_value = MagicMock()  # the selected entity exists

    with patch.object(
        DocumentService, "extract_data", new_callable=AsyncMock
    ) as mock_extract:
        mock_extract.return_value = _response()
        await DocumentService.upload_document(
            db,
            file_content=b"data",
            filename="receipt.pdf",
            content_type="application/pdf",
            entity_id=ENTITY_A,
        )

    stored = db.add.call_args.args[0]
    assert stored.entity_id == ENTITY_A


@pytest.mark.asyncio
async def test_store_document_does_not_reuse_another_entitys_bytes() -> None:
    """Content addressing dedupes bytes PER BOOK, never across companies.

    At HEAD the digest lookup ignored any scope (there was none) and handed
    the first row back — another company's document metadata included.
    """
    payload = b"shared bytes"
    digest = hashlib.sha256(payload).hexdigest()
    other = _document(entity_id=ENTITY_B, content_sha256=digest)

    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.execute.return_value = _result_one(other)
    db.get.return_value = MagicMock()

    stored = await DocumentService.store_document(
        db,
        payload,
        "receipt.pdf",
        "application/pdf",
        entity_id=ENTITY_A,
    )

    assert stored is not other
    assert stored.entity_id == ENTITY_A
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_store_document_reuses_same_entitys_bytes() -> None:
    """Dedup still works inside one company (backwards compatible)."""
    payload = b"shared bytes"
    digest = hashlib.sha256(payload).hexdigest()
    own = _document(entity_id=ENTITY_A, content_sha256=digest)

    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.execute.return_value = _result_one(own)
    db.get.return_value = MagicMock()

    stored = await DocumentService.store_document(
        db,
        payload,
        "receipt.pdf",
        "application/pdf",
        entity_id=ENTITY_A,
    )

    assert stored is own
    db.add.assert_not_called()


# ---------------------------------------------------------------------------
# H8 — a supplied link is verified, never trusted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_store_document_refuses_a_cross_entity_transaction_link() -> None:
    """The attachment may not point at another company's entry.

    At HEAD ``store_document`` accepted any ``transaction_id`` and only
    inherited the entity from it when the caller omitted one; passing the
    document's company explicitly stored a row that named both books.
    """
    transaction = _ledger_transaction(entity_id=ENTITY_B)

    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.execute.return_value = _result_one(transaction)

    with pytest.raises(DocumentServiceError) as exc_info:
        await DocumentService.store_document(
            db,
            b"data",
            "receipt.pdf",
            "application/pdf",
            transaction.id,
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 409
    assert "does not match the transaction's entity" in exc_info.value.message
    db.add.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_store_document_refuses_a_cross_entity_invoice_link() -> None:
    """The archived invoice copy is scoped the same way as a draft link."""
    invoice = SimpleNamespace(id=uuid.uuid4(), entity_id=ENTITY_B)

    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.execute.return_value = _result_one(invoice)

    with pytest.raises(DocumentServiceError) as exc_info:
        await DocumentService.store_document(
            db,
            b"data",
            "invoice.pdf",
            "application/pdf",
            invoice_id=invoice.id,
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 409
    assert "does not match the invoice's entity" in exc_info.value.message
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_store_document_refuses_a_link_to_a_missing_row() -> None:
    """A dangling link is a 404, like ``link_document``'s, not a stored row."""
    link_id = uuid.uuid4()

    db = AsyncMock()
    db.add = MagicMock()
    db.execute.return_value = _result_one(None)

    with pytest.raises(DocumentServiceError) as exc_info:
        await DocumentService.store_document(
            db,
            b"data",
            "receipt.pdf",
            "application/pdf",
            link_id,
            entity_id=ENTITY_A,
        )

    assert exc_info.value.status_code == 404
    assert "not found" in exc_info.value.message
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_store_document_inherits_the_verified_invoice_entity() -> None:
    """Verification still allows inheritance: the link supplies the company."""
    invoice = SimpleNamespace(id=uuid.uuid4(), entity_id=ENTITY_B)

    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.get.return_value = MagicMock()  # the inherited entity exists
    # first execute: the invoice link; second: the content-address lookup
    db.execute.side_effect = [_result_one(invoice), _result_one(None)]

    stored = await DocumentService.store_document(
        db,
        b"data",
        "invoice.pdf",
        "application/pdf",
        invoice_id=invoice.id,
    )

    assert stored.entity_id == ENTITY_B
    assert stored.invoice_id == invoice.id
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_store_document_refuses_links_in_two_different_books() -> None:
    """One document cannot justify a transaction and an invoice in two books."""
    transaction = _ledger_transaction(entity_id=ENTITY_A)
    invoice = SimpleNamespace(id=uuid.uuid4(), entity_id=ENTITY_B)

    db = AsyncMock()
    db.add = MagicMock()
    db.execute.side_effect = [_result_one(transaction), _result_one(invoice)]

    with pytest.raises(DocumentServiceError) as exc_info:
        await DocumentService.store_document(
            db,
            b"data",
            "receipt.pdf",
            "application/pdf",
            transaction.id,
            invoice_id=invoice.id,
        )

    assert exc_info.value.status_code == 409
    assert "different companies" in exc_info.value.message
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_list_documents_rechecks_the_scope_in_python() -> None:
    """A session double that ignores the SQL predicate must not leak rows.

    The listing relied on the SQL predicate alone, so a mocked/faulty
    session could hand another book's documents to the caller (and its count
    could advertise them).
    """
    other = _document(entity_id=ENTITY_B)

    count = MagicMock()
    count.scalar.return_value = 1
    page = MagicMock()
    page.scalars.return_value.all.return_value = [other]

    db = AsyncMock()
    db.execute.side_effect = [count, page]

    items, total = await DocumentService.list_documents(
        db, entity_id=ENTITY_A
    )

    assert items == []
    assert total == 0


@pytest.mark.asyncio
async def test_list_documents_unscoped_recheck_refuses_entity_rows() -> None:
    """The legacy NULL book is re-checked too, not just a named company."""
    owned = _document(entity_id=ENTITY_A)

    count = MagicMock()
    count.scalar.return_value = 1
    page = MagicMock()
    page.scalars.return_value.all.return_value = [owned]

    db = AsyncMock()
    db.execute.side_effect = [count, page]

    items, total = await DocumentService.list_documents(db)

    assert items == []
    assert total == 0


# ---------------------------------------------------------------------------
# Linking
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_link_document_refuses_another_entitys_transaction() -> None:
    """A company's document must not be attached to another company's entry."""
    document = _document(entity_id=ENTITY_A)
    transaction = _ledger_transaction(entity_id=ENTITY_B)

    db = AsyncMock()
    db.commit = AsyncMock()
    db.get.return_value = transaction

    with pytest.raises(DocumentServiceError) as exc_info:
        await DocumentService.link_document(
            db, document, transaction.id, entity_id=ENTITY_A
        )

    assert exc_info.value.status_code == 409
    assert document.transaction_id is None
    db.commit.assert_not_called()


@pytest.mark.asyncio
async def test_link_document_adopts_the_transaction_entity_for_legacy_rows() -> None:
    """A legacy (NULL) document is claimed by the book it is linked into."""
    document = _document(entity_id=None)
    transaction = _ledger_transaction(entity_id=ENTITY_B)

    db = AsyncMock()
    db.commit = AsyncMock()
    db.get.return_value = transaction

    await DocumentService.link_document(db, document, transaction.id)

    assert document.entity_id == ENTITY_B
    assert document.transaction_id == transaction.id
    db.commit.assert_called_once()


# ---------------------------------------------------------------------------
# Kolega M32 — the route caps the upload before buffering it
# ---------------------------------------------------------------------------


class _FakeUpload:
    """The slice of ``UploadFile`` the route uses, with read() recorded."""

    def __init__(
        self,
        content: bytes = b"",
        *,
        size: int | None = None,
        content_type: str = "application/pdf",
        filename: str = "receipt.pdf",
    ) -> None:
        self.content_type = content_type
        self.filename = filename
        self.size = len(content) if size is None else size
        self.reads: list[int | None] = []
        self._content = content
        self._position = 0

    async def read(self, size: int | None = None) -> bytes:
        self.reads.append(size)
        if size is None:
            chunk = self._content[self._position :]
        else:
            chunk = self._content[self._position : self._position + size]
        self._position += len(chunk)
        return chunk


@pytest.mark.asyncio
async def test_upload_route_refuses_oversized_file_before_reading_it() -> None:
    """``file.read()`` must not run for a body over the cap (Kolega M32).

    At HEAD the route called ``await file.read()`` first and only the service
    measured the result, so an unbounded body was buffered before the 413.
    """
    oversized = _FakeUpload(size=DocumentService.MAX_DOCUMENT_BYTES + 1)
    db = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await upload_document_route(
            request=SimpleNamespace(headers={}),
            file=oversized,
            scope_id=None,
            db=db,
        )

    assert exc_info.value.status_code == 413
    assert oversized.reads == []


@pytest.mark.asyncio
async def test_upload_route_reads_the_body_in_bounded_chunks() -> None:
    """A file of unknown size is read with a cap per call, never unbounded."""
    upload = _FakeUpload(content=b"data")
    db = AsyncMock()

    with patch.object(
        DocumentService, "upload_document", new_callable=AsyncMock
    ) as mock_upload:
        mock_upload.return_value = MagicMock()

        await upload_document_route(
            request=SimpleNamespace(headers={}),
            file=upload,
            scope_id=None,
            db=db,
        )

    assert upload.reads, "expected the route to read the body"
    assert all(size is not None for size in upload.reads)


# ---------------------------------------------------------------------------
# Routes resolve the selected company; the chat upload stamps it
# ---------------------------------------------------------------------------


def test_list_route_hands_the_resolved_entity_to_the_service() -> None:
    """Omitted ?entity_id= resolves the active company before the query.

    At HEAD the route passed ``entity_id=None`` straight through, which the
    service read as "no filter".
    """
    from fastapi.testclient import TestClient

    from src.index import app

    with patch(
        "src.routes.documents.resolve_entity_scope",
        new_callable=AsyncMock,
        return_value=ENTITY_A,
    ) as mock_scope, patch(
        "src.routes.documents.DocumentService.list_documents",
        new_callable=AsyncMock,
        return_value=([], 0),
    ) as mock_list:
        response = TestClient(app).get("/api/v1/documents/")

    assert response.status_code == 200
    mock_scope.assert_awaited_once()
    assert mock_list.await_args.kwargs["entity_id"] == ENTITY_A


def test_list_route_honours_the_entity_context_header() -> None:
    """X-Entity-Id is the same explicit selected company as the query."""
    from fastapi.testclient import TestClient

    from src.index import app

    with patch(
        "src.routes.documents.DocumentService.list_documents",
        new_callable=AsyncMock,
        return_value=([], 0),
    ) as mock_list:
        response = TestClient(app).get(
            "/api/v1/documents/",
            headers={"X-Entity-Id": str(ENTITY_A)},
        )

    assert response.status_code == 200
    assert mock_list.await_args.kwargs["entity_id"] == ENTITY_A


def test_orchestrator_document_upload_stamps_the_resolved_entity() -> None:
    """The chat's stored copy belongs to the company the upload resolved to.

    At HEAD ``store_document`` was called without a scope, so every chat
    upload landed in the legacy NULL book.
    """
    from fastapi.testclient import TestClient

    from src.index import app

    stored = SimpleNamespace(id=uuid.uuid4(), entity_id=ENTITY_A)
    preview = SimpleNamespace(
        status="preview",
        transaction_id=None,
        invoice_id=None,
        skill_id=None,
        legs=[],
        total_pence=0,
        formance_preview=None,
        contact=None,
        counterparty_required=False,
        suggested_counterparty=None,
        similar_contacts=None,
        source_text="Invoice text",
    )

    with patch(
        "src.routes.orchestrator._resolve_scope",
        new_callable=AsyncMock,
        return_value=ENTITY_A,
    ), patch(
        "src.routes.orchestrator.extract_document_text",
        return_value="Invoice text",
    ), patch(
        "src.routes.orchestrator.screen_injection",
        new_callable=AsyncMock,
    ), patch(
        "src.routes.orchestrator.DocumentService.store_document",
        new_callable=AsyncMock,
        return_value=stored,
    ) as mock_store, patch(
        "src.routes.orchestrator.orchestrate_document",
        new_callable=AsyncMock,
        return_value=preview,
    ):
        response = TestClient(app).post(
            "/api/v1/orchestrator/document",
            files={
                "file": ("bill.pdf", b"%PDF-1.4 test", "application/pdf"),
            },
        )

    assert response.status_code == 200
    assert mock_store.await_args.kwargs["entity_id"] == ENTITY_A


# ---------------------------------------------------------------------------
# Migration 053 — the scope, its index, its FK and the backfill
# ---------------------------------------------------------------------------


class _RecordingOp:
    """Records alembic operations without touching a database."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_column(self, table, column):
        self.calls.append(("add_column", table, column))

    def drop_column(self, table, name):
        self.calls.append(("drop_column", table, name))

    def create_index(self, name, table, columns):
        self.calls.append(("create_index", name, table, columns))

    def drop_index(self, name, table_name):
        self.calls.append(("drop_index", name, table_name))

    def create_foreign_key(
        self, name, source, referent, local, remote, ondelete=None
    ):
        self.calls.append(
            ("create_foreign_key", name, source, referent, local, remote, ondelete)
        )

    def drop_constraint(self, name, table, type_):
        self.calls.append(("drop_constraint", name, table, type_))

    def execute(self, statement):
        self.calls.append(("execute", str(statement)))


def _load_migration():
    path = VERSIONS / "053_documents_entity_scope.py"
    spec = importlib.util.spec_from_file_location("migration_053", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_053_sits_after_052() -> None:
    migration = _load_migration()
    assert migration.revision == "053"
    assert migration.down_revision == "052"


def test_053_upgrade_adds_scope_index_fk_and_backfills_both_links() -> None:
    migration = _load_migration()
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    kinds = [call[0] for call in recorder.calls]
    assert kinds == [
        "add_column",
        "create_index",
        "create_foreign_key",
        "execute",
        "execute",
    ]
    _, table, column = recorder.calls[0]
    assert table == "documents"
    assert column.name == "entity_id"
    assert column.nullable is True
    _, name, table, columns = recorder.calls[1]
    assert (name, table, columns) == (
        "ix_documents_entity_id",
        "documents",
        ["entity_id"],
    )
    _, fk_name, source, referent, local, remote, ondelete = recorder.calls[2]
    assert fk_name == "fk_documents_entity_id_entities"
    assert source == "documents" and referent == "entities"
    assert (local, remote, ondelete) == (["entity_id"], ["id"], "SET NULL")
    assert "transactions.entity_id" in recorder.calls[3][1]
    assert "invoices.entity_id" in recorder.calls[4][1]


def test_053_downgrade_drops_fk_index_and_column() -> None:
    migration = _load_migration()
    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()

    assert [call[0] for call in recorder.calls] == [
        "drop_constraint",
        "drop_index",
        "drop_column",
    ]
    assert recorder.calls[2] == ("drop_column", "documents", "entity_id")


def test_document_model_matches_053() -> None:
    column = Document.__table__.c.entity_id
    assert column.nullable is True
    assert isinstance(column.type, PGUUID)
    fk = next(iter(column.foreign_keys))
    assert fk.target_fullname == "entities.id"
    assert fk.ondelete == "SET NULL"
    index_names = {index.name for index in Document.__table__.indexes}
    assert "ix_documents_entity_id" in index_names
