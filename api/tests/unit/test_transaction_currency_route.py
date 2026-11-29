"""F1: a refused transaction currency is a 422 through the REST route.

``TransactionService.create_transaction`` refuses a currency that differs from
the entity's by raising the BASE ``TransactionServiceError(422)`` — not one of
the named subclasses — so the route's specific ``except`` clauses did not catch
it and the refusal escaped as a 500.  These tests drive the real service
method through ``POST /api/v1/transactions/`` with a fake session (no database):
the mismatch must be a 422 naming both currencies, and the ordinary GBP path
must keep returning 201.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from src.index import app
from src.models.account import Account
from src.models.transaction import Transaction
from src.services.transaction_service import TransactionService

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


class _Result:
    """Enough of a SQLAlchemy Result for the two reads the service makes."""

    def __init__(self, *, scalar=None, rows=()) -> None:
        self._scalar = scalar
        self._rows = list(rows)

    def scalar_one_or_none(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._rows


class _FakeSession:
    """AsyncSession stand-in: idempotency lookup, account lookup, entity get."""

    def __init__(self, entity, accounts) -> None:
        self.entity = entity
        self.accounts = accounts
        self.execute_calls = 0
        self.added: list = []

    async def execute(self, stmt):
        self.execute_calls += 1
        if self.execute_calls == 1:          # idempotency_key lookup
            return _Result(scalar=None)
        return _Result(rows=self.accounts)   # account validation

    async def get(self, model, pk):
        return self.entity

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                obj.id = uuid.uuid4()
            if isinstance(obj, Transaction):
                obj.created_at = NOW
                obj.updated_at = NOW

    async def commit(self):
        return None

    async def refresh(self, obj, attribute_names=None):
        return None


def _account(code: str) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=f"Account {code}",
        category="Asset" if code == "1000" else "Revenue",
        type="Bank" if code == "1000" else "Revenue",
        is_active=True,
        entity_id=None,
    )


def _payload(currency: str, bank: Account, revenue: Account) -> dict:
    return {
        "description": "Consulting sale",
        "currency": currency,
        "effective_date": date(2026, 11, 29).isoformat(),
        "idempotency_key": str(uuid.uuid4()),
        "postings": [
            {"account_id": str(bank.id), "debit_amount": 12_000},
            {"account_id": str(revenue.id), "credit_amount": 12_000},
        ],
    }


def _client_with_session(session: _FakeSession) -> TestClient:
    from src.config.database import get_db

    app.dependency_overrides[get_db] = lambda: session
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_db_override():
    from src.config.database import get_db

    yield
    app.dependency_overrides.pop(get_db, None)


def test_mismatched_currency_is_a_422_not_a_500() -> None:
    entity = SimpleNamespace(name="Acme Inc", currency="USD")
    bank, revenue = _account("1000"), _account("4000")

    response = _client_with_session(_FakeSession(entity, [bank, revenue])).post(
        "/api/v1/transactions/",
        json=_payload("GBP", bank, revenue),
        params={"entity_id": str(uuid.uuid4())},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert "GBP" in detail
    assert "USD" in detail


def test_a_matching_currency_still_creates_a_draft() -> None:
    entity = SimpleNamespace(name="Acme Ltd", currency="GBP")
    bank, revenue = _account("1000"), _account("4000")

    response = _client_with_session(_FakeSession(entity, [bank, revenue])).post(
        "/api/v1/transactions/",
        json=_payload("GBP", bank, revenue),
        params={"entity_id": str(uuid.uuid4())},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["currency"] == "GBP"
    assert body["status"] == "draft"


@pytest.mark.asyncio
async def test_the_service_still_raises_the_base_error_the_route_translates() -> None:
    """The attributes the route relies on: status_code and message exist."""
    from src.services.transaction_service import TransactionServiceError
    from src.validators.transaction import TransactionCreate

    entity = SimpleNamespace(name="Acme Inc", currency="USD")
    bank, revenue = _account("1000"), _account("4000")
    data = TransactionCreate(**_payload("EUR", bank, revenue))

    with pytest.raises(TransactionServiceError) as caught:
        await TransactionService.create_transaction(
            _FakeSession(entity, [bank, revenue]), data, entity_id=uuid.uuid4()
        )
    exc = caught.value
    assert type(exc) is TransactionServiceError
    assert exc.status_code == 422
    assert "EUR" in exc.message and "USD" in exc.message


@pytest.mark.asyncio
async def test_an_invoice_journal_refusal_is_mapped_for_the_invoice_routes() -> None:
    """The audit: approve_invoice -> post_invoice_gl -> create_transaction.

    The invoice routes map ``InvoiceServiceError`` and nothing else, so a
    refusal raised by the transaction service used to escape approve_invoice
    as a 500. It is translated at the boundary instead.
    """
    from unittest.mock import AsyncMock, MagicMock, patch

    from src.services.invoice_service import InvoiceService, InvoiceServiceError
    from src.services.transaction_service import TransactionServiceError
    from src.validators.transaction import PostingCreate

    invoice = SimpleNamespace(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        issue_date=date(2026, 11, 20),
        currency="EUR",
        contact_id=None,
        entity_id=uuid.uuid4(),
    )
    db = AsyncMock()
    db.add = MagicMock()
    postings = [
        PostingCreate(account_id=uuid.uuid4(), debit_amount=500),
        PostingCreate(account_id=uuid.uuid4(), credit_amount=500),
    ]
    refusal = TransactionServiceError(
        "transaction currency EUR does not match Acme Inc's currency USD — "
        "one company keeps one set of books.",
        status_code=422,
    )

    with patch.object(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=invoice.entity_id)
    ), patch.object(
        InvoiceService, "build_invoice_postings", AsyncMock(return_value=postings)
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(side_effect=refusal),
    ):
        with pytest.raises(InvoiceServiceError) as caught:
            await InvoiceService.post_invoice_gl(db, invoice)

    assert caught.value.status_code == 422
    assert caught.value.error_type == "invoice_journal_refused"
    assert "EUR" in caught.value.message and "USD" in caught.value.message
