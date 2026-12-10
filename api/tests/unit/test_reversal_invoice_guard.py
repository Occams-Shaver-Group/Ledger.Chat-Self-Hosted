"""F55 for reversals: an invoice's posted journal cannot be reversed generically."""

from __future__ import annotations

import uuid
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.transaction import Posting, Transaction
from src.services.transaction_service import (
    TransactionOwnedByInvoiceError,
    TransactionOwnedByMigrationError,
    TransactionService,
)


@pytest.mark.asyncio
async def test_an_invoice_owned_journal_cannot_be_reversed_by_the_generic_path() -> None:
    tx_id = uuid.uuid4()
    original = Transaction(
        id=tx_id,
        reference="JE-2026-0001",
        description="Invoice journal",
        currency="GBP",
        status="posted",
        effective_date=date(2026, 12, 7),
        total_amount=10_000,
    )
    original.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=10_000,
            credit_amount=0,
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=10_000,
        ),
    ]

    db = AsyncMock()
    db.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=original)
    )
    db.add = MagicMock()
    invoice_id = uuid.uuid4()

    with patch.object(
        TransactionService,
        "_invoice_owner_id",
        AsyncMock(return_value=invoice_id),
    ):
        with pytest.raises(TransactionOwnedByInvoiceError):
            await TransactionService.reverse_transaction(db, tx_id)

    assert original.status == "posted"
    db.add.assert_not_called()


@pytest.mark.asyncio
async def test_a_batch_stamped_journal_cannot_be_reversed_by_the_generic_path() -> None:
    """A cutover batch owns its journals; only rollback may unwind them."""
    tx_id = uuid.uuid4()
    batch_id = uuid.uuid4()
    original = Transaction(
        id=tx_id,
        reference="MIG-AR-INVOICE-1",
        description="Migrated opening AR invoice",
        currency="GBP",
        status="posted",
        effective_date=date(2026, 6, 30),
        total_amount=10_000,
        migration_batch_id=batch_id,
    )
    original.postings = [
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=10_000,
            credit_amount=0,
        ),
        Posting(
            id=uuid.uuid4(),
            transaction_id=tx_id,
            account_id=uuid.uuid4(),
            debit_amount=0,
            credit_amount=10_000,
        ),
    ]

    db = AsyncMock()
    db.execute.return_value = MagicMock(
        scalar_one_or_none=MagicMock(return_value=original)
    )
    db.add = MagicMock()

    with patch.object(
        TransactionService,
        "_invoice_owner_id",
        AsyncMock(return_value=None),
    ):
        with pytest.raises(TransactionOwnedByMigrationError) as raised:
            await TransactionService.reverse_transaction(db, tx_id)

    assert raised.value.migration_batch_id == batch_id
    assert original.status == "posted"
    db.add.assert_not_called()
