"""F64-3 — the refusals (Contract F64-3 C2).

A foreign document without a usable rate is refused by name, on the
transaction path and on the invoice path; a same-currency document refuses a
rate other than 1. Nothing is written before the refusal.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.invoice import Invoice
from src.services import fx
from src.services.invoice_service import (
    InvoiceService,
    InvoiceServiceError,
    TAX_SYSTEM_VAT,
)
from src.services.transaction_service import (
    TransactionService,
    TransactionServiceError,
)
from src.validators.invoice import InvoiceCreate, InvoiceLineCreate
from src.validators.transaction import PostingCreate, TransactionCreate


def _db(entity: SimpleNamespace) -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.get = AsyncMock(return_value=entity)
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute = AsyncMock(return_value=result)
    return db


def _entity() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(), name="Blue Harbour Ltd", currency="GBP"
    )


def _transaction(currency: str | None, exchange_rate: str | None) -> TransactionCreate:
    return TransactionCreate(
        description="EUR supplier bill",
        currency=currency,
        exchange_rate=exchange_rate,
        effective_date=date(2026, 11, 30),
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(account_id=uuid.uuid4(), debit_amount=1000),
            PostingCreate(account_id=uuid.uuid4(), credit_amount=1000),
        ],
    )


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_foreign_transaction_without_a_rate_is_refused_by_name(
    monkeypatch,
) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        TransactionService, "_validate_accounts", AsyncMock(return_value=None)
    )

    with pytest.raises(TransactionServiceError) as raised:
        await TransactionService.create_transaction(
            db, _transaction("EUR", None), entity_id=entity.id
        )

    assert raised.value.error_type == "fx_rate_required"
    assert "EUR" in raised.value.message
    assert "GBP" in raised.value.message
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_bad_transaction_rate_is_refused_by_name(monkeypatch) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        TransactionService, "_validate_accounts", AsyncMock(return_value=None)
    )

    for bad in ("0", "-1", "junk", "1.123456789"):
        with pytest.raises(TransactionServiceError) as raised:
            await TransactionService.create_transaction(
                db, _transaction("EUR", bad), entity_id=entity.id
            )
        assert raised.value.error_type == "fx_rate_invalid"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_rate_on_a_same_currency_transaction_is_refused(
    monkeypatch,
) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        TransactionService, "_validate_accounts", AsyncMock(return_value=None)
    )

    with pytest.raises(TransactionServiceError) as raised:
        await TransactionService.create_transaction(
            db, _transaction("GBP", "0.85"), entity_id=entity.id
        )

    assert raised.value.error_type == "fx_rate_invalid"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_foreign_transaction_with_a_rate_posts_base_legs(
    monkeypatch,
) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        TransactionService, "_validate_accounts", AsyncMock(return_value=None)
    )

    await TransactionService.create_transaction(
        db, _transaction("EUR", "0.85"), entity_id=entity.id
    )

    added = [call.args[0] for call in db.add.call_args_list]
    txn = added[0]
    assert txn.currency == "EUR"
    assert txn.exchange_rate_e8 == 85_000_000
    assert txn.base_currency == "GBP"
    # The row keeps the DOCUMENT total; its postings are base (F64-3).
    assert txn.total_amount == 1000
    postings = added[1:]
    assert sum(p.debit_amount for p in postings) == 850
    assert sum(p.credit_amount for p in postings) == 850


@pytest.mark.asyncio
async def test_a_leg_that_translates_to_zero_is_refused_by_name(
    monkeypatch,
) -> None:
    """A 1-cent leg at 0.51 cannot be a posting; refuse, never 500."""
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        TransactionService, "_validate_accounts", AsyncMock(return_value=None)
    )
    data = TransactionCreate(
        description="Two tiny legs",
        currency="EUR",
        exchange_rate="0.51",
        effective_date=date(2026, 11, 30),
        idempotency_key=uuid.uuid4(),
        postings=[
            PostingCreate(account_id=uuid.uuid4(), debit_amount=1),
            PostingCreate(account_id=uuid.uuid4(), debit_amount=1),
            PostingCreate(account_id=uuid.uuid4(), credit_amount=2),
        ],
    )

    with pytest.raises(TransactionServiceError) as raised:
        await TransactionService.create_transaction(
            db, data, entity_id=entity.id
        )

    assert raised.value.error_type == "fx_amount_too_small"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_same_currency_transaction_is_untouched(monkeypatch) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        TransactionService, "_validate_accounts", AsyncMock(return_value=None)
    )

    await TransactionService.create_transaction(
        db, _transaction("GBP", None), entity_id=entity.id
    )

    added = [call.args[0] for call in db.add.call_args_list]
    txn = added[0]
    assert txn.currency == "GBP"
    assert txn.exchange_rate_e8 is None
    assert txn.base_currency == "GBP"
    postings = added[1:]
    assert [p.debit_amount for p in postings] == [1000, 0]

    # And the caller's own objects were not mutated in place.
    assert _transaction("GBP", None).postings[0].debit_amount == 1000


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_foreign_invoice_without_a_rate_is_refused(monkeypatch) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        InvoiceService, "_entity_scope_for", AsyncMock(return_value=entity.id)
    )
    monkeypatch.setattr(
        InvoiceService,
        "_entity_tax_system",
        AsyncMock(return_value=TAX_SYSTEM_VAT),
    )
    data = InvoiceCreate(
        contact_id=uuid.uuid4(),
        issue_date=date(2026, 11, 30),
        due_date=date(2026, 12, 30),
        currency="EUR",
        lines=[
            InvoiceLineCreate(
                description="Widgets", quantity=1, unit_price=1000, vat_rate="20%"
            )
        ],
    )

    with pytest.raises(InvoiceServiceError) as raised:
        await InvoiceService.create_invoice(db, data)

    assert raised.value.error_type == "fx_rate_required"
    assert "EUR" in raised.value.message
    assert "GBP" in raised.value.message
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_bad_invoice_rate_is_refused(monkeypatch) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        InvoiceService, "_entity_scope_for", AsyncMock(return_value=entity.id)
    )
    monkeypatch.setattr(
        InvoiceService,
        "_entity_tax_system",
        AsyncMock(return_value=TAX_SYSTEM_VAT),
    )
    data = InvoiceCreate(
        contact_id=uuid.uuid4(),
        issue_date=date(2026, 11, 30),
        due_date=date(2026, 12, 30),
        currency="EUR",
        exchange_rate="1.123456789",
        lines=[
            InvoiceLineCreate(
                description="Widgets", quantity=1, unit_price=1000, vat_rate="20%"
            )
        ],
    )

    with pytest.raises(InvoiceServiceError) as raised:
        await InvoiceService.create_invoice(db, data)

    assert raised.value.error_type == "fx_rate_invalid"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_rate_on_a_same_currency_invoice_is_refused(monkeypatch) -> None:
    entity = _entity()
    db = _db(entity)
    monkeypatch.setattr(
        InvoiceService, "_entity_scope_for", AsyncMock(return_value=entity.id)
    )
    monkeypatch.setattr(
        InvoiceService,
        "_entity_tax_system",
        AsyncMock(return_value=TAX_SYSTEM_VAT),
    )
    data = InvoiceCreate(
        contact_id=uuid.uuid4(),
        issue_date=date(2026, 11, 30),
        due_date=date(2026, 12, 30),
        currency="GBP",
        exchange_rate="0.85",
        lines=[
            InvoiceLineCreate(
                description="Widgets", quantity=1, unit_price=1000, vat_rate="20%"
            )
        ],
    )

    with pytest.raises(InvoiceServiceError) as raised:
        await InvoiceService.create_invoice(db, data)

    assert raised.value.error_type == "fx_rate_invalid"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_legacy_foreign_invoice_with_no_rate_cannot_post(monkeypatch) -> None:
    """A foreign row written outside the service must not post at a guess."""
    entity = _entity()
    db = _db(entity)
    invoice = Invoice(
        id=uuid.uuid4(),
        entity_id=entity.id,
        reference="INV-EUR-LEGACY",
        status="draft",
        issue_date=date(2026, 11, 30),
        due_date=date(2026, 12, 30),
        subtotal=1000,
        vat_total=200,
        total=1200,
        currency="EUR",
        exchange_rate_e8=None,
        lines=[],
    )
    monkeypatch.setattr(
        InvoiceService,
        "_invoice_entity_scope",
        AsyncMock(return_value=entity.id),
    )
    monkeypatch.setattr(
        InvoiceService,
        "_entity_tax_system",
        AsyncMock(return_value=TAX_SYSTEM_VAT),
    )

    with pytest.raises(InvoiceServiceError) as raised:
        await InvoiceService.build_invoice_postings(db, invoice)

    assert raised.value.error_type == "fx_rate_required"
