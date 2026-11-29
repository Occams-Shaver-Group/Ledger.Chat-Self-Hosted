"""F64-3 — the supplier e-invoice importer accepts a foreign bill with a rate.

The supplier's document carries amounts, not a rate (Contract F64-3 A5): a
foreign bill imports only when the caller supplies ``exchange_rate`` and its
draft posts base; without one it is refused by name before any write.
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.services.document_service import DocumentService
from src.services.e_invoice import EInvoice, EInvoiceService, Line, Party, TaxSubtotal
from src.services.e_invoice_import import (
    EInvoiceImportService,
    ImportFxRateInvalidError,
    ImportFxRateRequiredError,
)
from src.services.transaction_service import TransactionService


def _foreign_document() -> bytes:
    document = EInvoice(
        profile="en16931",
        number="SUP-EUR-0042",
        issue_date=date(2026, 3, 1),
        due_date=date(2026, 3, 31),
        currency="EUR",
        buyer_reference=None,
        payment_means_code=None,
        payment_terms=None,
        note=None,
        exemption_reason=None,
        seller=Party(
            "Contoso Supplies", "9 Supplier Way", "Manchester", "M1 1AA",
            "GB", None, "GB111222333",
        ),
        buyer=Party(
            "Blue Harbour Ltd", "1 Harbour Road", "Bristol", "BS1 4AA",
            "GB", "01234567", "GB123456789",
        ),
        lines=(Line(1, "Consulting", 1, 100_000, 100_000, "S", 2000, 20_000),),
        tax_subtotals=(TaxSubtotal("S", 2000, 100_000, 20_000),),
        seller_vat_registered=True,
        line_total=100_000,
        tax_total=20_000,
        grand_total=120_000,
        due=120_000,
    )
    return EInvoiceService.to_ubl(document)


def _entity() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        currency="GBP",
        name="Blue Harbour Ltd",
        vat_number="GB123456789",
        country="GB",
    )


def _db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    return db


def _patch_import_helpers(monkeypatch, entity):
    contact = SimpleNamespace(id=uuid.uuid4(), name="Contoso Supplies")
    monkeypatch.setattr(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    )
    monkeypatch.setattr(
        EInvoiceImportService,
        "_resolve_supplier",
        AsyncMock(return_value=(contact, False)),
    )
    monkeypatch.setattr(
        "src.services.orchestrator._find_duplicate_document",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        EInvoiceImportService,
        "_expense_account",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    )
    monkeypatch.setattr(
        EInvoiceImportService,
        "_vat_account",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    )
    monkeypatch.setattr(
        EInvoiceImportService,
        "_creditor_account",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    )
    monkeypatch.setattr(
        DocumentService,
        "store_document",
        AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4())),
    )
    created = SimpleNamespace(id=uuid.uuid4(), status="draft")
    create = AsyncMock(return_value=created)
    monkeypatch.setattr(
        TransactionService, "create_transaction", create
    )
    return contact, create


@pytest.mark.asyncio
async def test_a_foreign_bill_imports_with_the_callers_rate(monkeypatch) -> None:
    entity = _entity()
    db = _db()
    contact, create = _patch_import_helpers(monkeypatch, entity)

    result = await EInvoiceImportService.import_document(
        db,
        _foreign_document(),
        expense_account_code="5000",
        create_supplier=True,
        exchange_rate="0.85",
    )

    assert result["status"] == "draft"
    assert result["currency"] == "EUR"
    # The document's own totals are unchanged ...
    assert result["totals"] == {
        "line_total": 100_000,
        "tax_total": 20_000,
        "grand_total": 120_000,
    }
    # ... and the draft is created with the rate, so its journal posts base.
    data = create.call_args.args[1]
    assert data.currency == "EUR"
    assert create.call_args.kwargs["rate_e8"] == 85_000_000
    assert sum(p.debit_amount for p in data.postings) == 120_000


@pytest.mark.asyncio
async def test_a_foreign_bill_without_a_rate_is_refused_before_any_write(
    monkeypatch,
) -> None:
    entity = _entity()
    db = _db()
    _, create = _patch_import_helpers(monkeypatch, entity)

    with pytest.raises(ImportFxRateRequiredError) as raised:
        await EInvoiceImportService.import_document(
            db, _foreign_document(), expense_account_code="5000"
        )

    assert raised.value.code == "fx_rate_required"
    assert "EUR" in raised.value.message
    assert "GBP" in raised.value.message
    create.assert_not_called()


@pytest.mark.asyncio
async def test_an_unusable_rate_is_refused_by_name(monkeypatch) -> None:
    entity = _entity()
    db = _db()
    _, create = _patch_import_helpers(monkeypatch, entity)

    for bad in ("0", "-1", "junk", "1.123456789"):
        with pytest.raises(ImportFxRateInvalidError) as raised:
            await EInvoiceImportService.import_document(
                db,
                _foreign_document(),
                expense_account_code="5000",
                exchange_rate=bad,
            )
        assert raised.value.code == "fx_rate_invalid"
    create.assert_not_called()
