# /Users/johnpellew/agentic-accounting-v3/api/tests/test_orchestrator_document_link.py

"""Contract F47 — the /document upload is stored and linked to its draft.

Route-level tests with a small in-memory fake session (the same mocked-DB
style as tests/unit/test_orchestrator*.py): the extractor and the
orchestrator are patched at the route seam, DocumentService runs for real
against the fake session, and nothing touches Postgres or an LLM.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from collections.abc import Iterator
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.config.database import get_db
from src.index import app
from src.models.document import Document
from src.services.document_service import DocumentService
from src.services.orchestrator import OrchestrateResult, PreviewLeg

PAYLOAD = b"%PDF-1.4 the bill that justified the entry"
DOC_TEXT = "ACME OFFICE SUPPLIES LTD\nInvoice INV-1001\nTotal due 120.00\n"
DOC_FILES = {"file": ("acme-invoice.pdf", PAYLOAD, "application/pdf")}

#: The route module seam used to resolve the entity scope in these tests.
SCOPE_SEAM = "src.routes.orchestrator.resolve_entity_scope"


class _FakeResult:
    """Minimal stand-in for a SQLAlchemy Result (scalar lookups only)."""

    def __init__(self, value: object = None) -> None:
        self._value = value

    def scalar_one_or_none(self) -> object:
        return self._value


class _FakeSession:
    """A session just rich enough for DocumentService.store_document."""

    def __init__(self) -> None:
        self.documents: list[Document] = []
        self.commits = 0

    def add(self, obj: Document) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.documents.append(obj)

    async def get(self, model: object, pk: object, **kwargs: object) -> object:
        """Answer the entity-scope link lookup (H8) for the draft row."""
        name = getattr(model, "__name__", "")
        if name == "Transaction":
            return type(
                "LinkedTransaction",
                (),
                {"id": pk, "entity_id": None, "invoice_id": None},
            )()
        if name == "Invoice":
            return type("LinkedInvoice", (), {"id": pk, "entity_id": None})()
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        """A failed store is rolled back without killing the preview."""

    async def refresh(self, obj: Document) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()

    async def execute(self, stmt: object) -> _FakeResult:
        """Answer the content-address lookup; return None for anything else."""
        params = stmt.compile().params  # type: ignore[attr-defined]
        digest = next(
            (value for value in params.values() if isinstance(value, str)),
            None,
        )
        for document in self.documents:
            if document.content_sha256 == digest:
                return _FakeResult(document)
        return _FakeResult(None)


@pytest.fixture
def session() -> Iterator[_FakeSession]:
    """Install a fake DB session for the request and restore afterwards."""
    fake = _FakeSession()
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = lambda: fake
    try:
        yield fake
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _preview(transaction_id: uuid.UUID) -> OrchestrateResult:
    result = OrchestrateResult.preview(
        transaction_id=transaction_id,
        skill_id="supplier-invoice",
        legs=[
            PreviewLeg(
                code="5000",
                name="Office Expenses",
                account_class="Expense",
                debit_pence=12000,
                credit_pence=0,
                description="Acme invoice INV-1001",
            ),
            PreviewLeg(
                code="2000",
                name="Trade Creditors",
                account_class="Liability",
                debit_pence=0,
                credit_pence=12000,
                description="Acme invoice INV-1001",
            ),
        ],
        total_pence=12000,
        formance_preview=[
            {
                "source": "2000",
                "destination": "5000",
                "amount": "120.00",
                "asset": "GBP/2",
            }
        ],
    )
    result.source_text = DOC_TEXT.strip()[:500]
    return result


def _post_document(
    client: TestClient,
    transaction_id: uuid.UUID,
) -> object:
    """POST the fixed upload with the orchestrator mocked to a preview."""
    with (
        patch(
            "src.routes.orchestrator.extract_document_text", return_value=DOC_TEXT
        ),
        patch(SCOPE_SEAM, AsyncMock(return_value=None)),
        patch(
            "src.routes.orchestrator.orchestrate_document", new_callable=AsyncMock
        ) as mock,
    ):
        mock.return_value = _preview(transaction_id)
        return client.post("/api/v1/orchestrator/document", files=DOC_FILES)


# ---------------------------------------------------------------------------
# Success criteria 1 — one document row, one object, linked to the draft
# ---------------------------------------------------------------------------


def test_document_upload_stores_one_document_and_links_the_draft(
    client: TestClient, session: _FakeSession
) -> None:
    transaction_id = uuid.uuid4()
    response = _post_document(client, transaction_id)

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "preview"
    assert len(session.documents) == 1

    document = session.documents[0]
    assert body["document_id"] == str(document.id)
    # The draft's id is on the stored row.
    assert document.transaction_id == transaction_id
    # The bytes were kept, content-addressed.
    digest = hashlib.sha256(PAYLOAD).hexdigest()
    assert document.content == PAYLOAD
    assert document.content_sha256 == digest
    assert document.minio_key == f"documents/{digest}"
    assert document.filename == "acme-invoice.pdf"


# ---------------------------------------------------------------------------
# Success criteria 2 — identical bytes reuse one blob, no double store
# ---------------------------------------------------------------------------


def test_identical_bytes_twice_reuse_one_blob(
    client: TestClient, session: _FakeSession
) -> None:
    first_tx, second_tx = uuid.uuid4(), uuid.uuid4()

    with (
        patch(
            "src.routes.orchestrator.extract_document_text", return_value=DOC_TEXT
        ),
        patch(SCOPE_SEAM, AsyncMock(return_value=None)),
        patch(
            "src.routes.orchestrator.orchestrate_document", new_callable=AsyncMock
        ) as orchestrate,
    ):
        orchestrate.return_value = _preview(first_tx)
        first = client.post("/api/v1/orchestrator/document", files=DOC_FILES)

        orchestrate.return_value = _preview(second_tx)
        second = client.post("/api/v1/orchestrator/document", files=DOC_FILES)

    assert first.status_code == 200 and second.status_code == 200
    # Content addressing: one row, one object key, the bytes stored once.
    assert len(session.documents) == 1
    assert len({document.minio_key for document in session.documents}) == 1
    assert session.documents[0].content == PAYLOAD
    # The second response may carry the same document id — it does.
    assert first.json()["document_id"] == second.json()["document_id"]
    assert second.json()["document_id"] == str(session.documents[0].id)


# ---------------------------------------------------------------------------
# Success criteria 3 — a storage failure never blocks the preview
# ---------------------------------------------------------------------------


def test_storage_failure_previews_with_null_document_id(
    client: TestClient, session: _FakeSession, caplog: pytest.LogCaptureFixture
) -> None:
    transaction_id = uuid.uuid4()

    with (
        patch(
            "src.routes.orchestrator.extract_document_text", return_value=DOC_TEXT
        ),
        patch(SCOPE_SEAM, AsyncMock(return_value=None)),
        patch(
            "src.routes.orchestrator.orchestrate_document", new_callable=AsyncMock
        ) as orchestrate,
        patch.object(
            DocumentService,
            "store_document",
            new_callable=AsyncMock,
            side_effect=RuntimeError("object store is down"),
        ),
        caplog.at_level(logging.WARNING, logger="src.routes.orchestrator"),
    ):
        orchestrate.return_value = _preview(transaction_id)
        response = client.post(
            "/api/v1/orchestrator/document", files=DOC_FILES
        )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "preview"
    assert body["document_id"] is None
    assert session.documents == []
    # The failure is logged, never silent.
    assert "could not store" in caplog.text
    assert "object store is down" in caplog.text
