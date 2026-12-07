"""G1: a refused credit-note / cancellation journal is a 422, not a 500.

``approve_invoice`` translates the BASE ``TransactionServiceError`` (the
currency-mismatch refusal, which is not one of the named subclasses) into
``InvoiceServiceError(422, "invoice_journal_refused")``.  The credit-note and
cancel paths did not, and the credit-note route did not map
``InvoiceServiceError`` at all — so a pre-fix GBP invoice on a USD entity blew
up as a 500 AFTER the credit note had already been committed.  These tests
drive the real service methods through the real REST routes with a fake
session and the REAL ``TransactionService`` (only the invoice's posting
builder and contact-balance refresh are patched, since the refusal happens
before either matters).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.account import Account
from src.models.invoice import Invoice
from src.models.transaction import Transaction
from src.services.invoice_service import InvoiceService
from src.validators.transaction import PostingCreate

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Fake session — enough SQLAlchemy for create_credit_note / cancel_invoice
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, *, scalar=None, rows=()) -> None:
        self._scalar = scalar
        self._rows = list(rows)

    def scalar_one_or_none(self):
        if self._scalar is not None:
            return self._scalar
        return self._rows[0] if self._rows else None

    def scalar_one(self):
        if self._scalar is not None:
            return self._scalar
        return self._rows[0] if self._rows else None

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    """Credit-note reference count, idempotency lookup, account validation."""

    def __init__(self, invoice: Invoice, tx: Transaction | None = None) -> None:
        self.invoice = invoice
        self.tx = tx
        self.entity = SimpleNamespace(
            id=invoice.entity_id, name="Acme Inc", currency="USD"
        )
        self.postings = _postings(invoice)
        self.accounts = [
            Account(
                id=p.account_id,
                code="1000",
                name="Account",
                category="Asset",
                type="Bank",
                is_active=True,
                entity_id=invoice.entity_id,
            )
            for p in self.postings
        ]
        self.execute_calls = 0
        self.added: list = []
        self.commits = 0
        self.rolled_back = False

    async def execute(self, stmt):
        # The route now resolves the request scope when ?entity_id= is
        # omitted. Answer that lookup explicitly instead of letting it
        # consume one of the canned reference/idempotency results.
        sql = str(stmt)
        if "FROM entities" in sql:
            return _Result(rows=[self.entity])
        # The route now loads the invoice (and its settlement) before the
        # credit-note service runs; answer those lookups explicitly so they
        # do not consume the reference/idempotency sequence.
        if "FROM invoice_settlements" in sql:
            return _Result(scalar=None)
        if "FROM credit_notes" in sql and "count" in sql.lower():
            return _Result(scalar=0)
        if "FROM accounts" in sql:
            return _Result(rows=self.accounts)
        if "FROM transactions" in sql:
            return _Result(scalar=None)
        self.execute_calls += 1
        if self.invoice.status != "draft":
            # credit note: 1) CN reference count, 2) idempotency, 3) accounts
            if self.execute_calls == 1:
                return _Result(scalar=0)
            if self.execute_calls == 2:
                return _Result(scalar=None)
            return _Result(rows=self.accounts)
        # cancel: 1) idempotency, 2) account validation
        if self.execute_calls == 1:
            return _Result(scalar=None)
        return _Result(rows=self.accounts)

    async def get(self, model, pk, **kwargs):
        if model is Invoice:
            return self.invoice
        if model is Transaction:
            return self.tx
        if model is Account:
            return next((a for a in self.accounts if a.id == pk), None)
        return self.entity

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if obj.__class__.__name__ == "CreditNote":
                obj.created_at = NOW
            if isinstance(obj, Transaction):
                obj.created_at = NOW
                obj.updated_at = NOW

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rolled_back = True
        self.added.clear()

    async def refresh(self, obj, attribute_names=None):
        return None


def _invoice(status: str = "sent", currency: str = "GBP") -> Invoice:
    """A pre-fix GBP invoice owned by a USD entity."""
    return Invoice(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        contact_id=uuid.uuid4(),
        entity_id=uuid.uuid4(),
        status=status,
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 12, 1),
        subtotal=100_000,
        vat_total=20_000,
        total=120_000,
        currency=currency,
        lines=[],
        contact=None,
        created_at=NOW,
        updated_at=NOW,
    )


def _postings(invoice: Invoice) -> list[PostingCreate]:
    return [
        PostingCreate(
            account_id=uuid.uuid4(),
            debit_amount=invoice.total,
            credit_amount=0,
            description="Accounts Receivable",
        ),
        PostingCreate(
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=invoice.total,
            description="Revenue",
        ),
    ]


@pytest.fixture(autouse=True)
def _clear_db_override():
    from src.config.database import get_db

    yield
    app.dependency_overrides.pop(get_db, None)


def _client(session: _FakeSession) -> TestClient:
    from src.config.database import get_db

    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


# ---------------------------------------------------------------------------
# Credit note
# ---------------------------------------------------------------------------


def test_credit_note_on_a_refused_journal_is_a_422_and_writes_nothing() -> None:
    invoice = _invoice(status="sent")
    session = _FakeSession(invoice)

    with patch.object(
        InvoiceService, "build_invoice_postings", AsyncMock(return_value=session.postings)
    ), patch.object(
        InvoiceService, "_update_contact_balance", AsyncMock()
    ):
        response = _client(session).post(
            f"/api/v1/invoices/{invoice.id}/credit-note",
            params={"reason": "wrong currency"},
        )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["type"] == "invoice_journal_refused"
    assert "GBP" in detail["message"] and "USD" in detail["message"]
    # The refusal rolled back: no credit note and no journal reached the DB.
    assert session.commits == 0
    assert session.added == []
    assert session.rolled_back is True


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------


def test_cancel_on_a_refused_reversal_is_a_422_and_writes_nothing() -> None:
    invoice = _invoice(status="draft")
    tx = Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0001",
        description="Invoice INV-2026-0001",
        currency="GBP",
        status="posted",
        total_amount=120_000,
        effective_date=date(2026, 11, 1),
        created_at=NOW,
        updated_at=NOW,
    )
    invoice.transaction_id = tx.id
    session = _FakeSession(invoice, tx)

    with patch.object(
        InvoiceService, "build_invoice_postings", AsyncMock(return_value=session.postings)
    ):
        response = _client(session).post(f"/api/v1/invoices/{invoice.id}/cancel")

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["type"] == "invoice_journal_refused"
    assert session.commits == 0
    assert session.added == []
    assert session.rolled_back is True
    assert invoice.status == "draft"


# ---------------------------------------------------------------------------
# The ordinary GBP book is unchanged
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_normal_gbp_invoice_still_credits() -> None:
    invoice = _invoice(status="sent")
    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(return_value=invoice)
    created = SimpleNamespace(id=uuid.uuid4())

    async def _refresh(obj):
        obj.id = obj.id or uuid.uuid4()
        obj.created_at = NOW

    db.refresh = _refresh

    with patch.object(
        InvoiceService, "_generate_cn_reference", AsyncMock(return_value="CN-2026-0001")
    ), patch.object(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=invoice.entity_id)
    ), patch.object(
        InvoiceService, "build_invoice_postings", AsyncMock(return_value=_postings(invoice))
    ), patch.object(
        InvoiceService, "_update_contact_balance", AsyncMock()
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ), patch(
        "src.services.transaction_service.TransactionService.post_transaction",
        AsyncMock(return_value=created),
    ):
        response = await InvoiceService.create_credit_note(db, invoice.id)

    assert response.reference == "CN-2026-0001"
    assert response.total == -120_000
    assert invoice.status == "cancelled"
    assert db.commit.await_count >= 1


@pytest.mark.asyncio
async def test_a_normal_gbp_invoice_still_cancels() -> None:
    invoice = _invoice(status="draft")
    invoice.lines = []
    tx = SimpleNamespace(id=uuid.uuid4(), status="posted")
    invoice.transaction_id = tx.id

    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(side_effect=lambda model, pk, **kw: invoice if model is Invoice else tx)
    reversal = SimpleNamespace(id=uuid.uuid4(), status="draft")

    with patch.object(
        InvoiceService, "build_invoice_postings", AsyncMock(return_value=_postings(invoice))
    ), patch.object(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=invoice.entity_id)
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=reversal),
    ), patch(
        "src.services.transaction_service.TransactionService.post_transaction",
        AsyncMock(return_value=SimpleNamespace(id=reversal.id, status="posted")),
    ):
        response = await InvoiceService.cancel_invoice(db, invoice.id)

    assert response.status == "cancelled"
    assert invoice.status == "cancelled"
    assert db.commit.await_count >= 1
