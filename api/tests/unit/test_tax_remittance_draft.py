"""F63-4b section C — the remittance drafts a balanced entry and posts nothing.

DR the entity's sales-tax liability (2200, resolved through
``tax_liability_code``), CR its bank account (the chart's 1000: the
``bank_accounts`` row the caller names carries no link to the chart). The
transaction is ``draft``; approving it is the existing transaction flow.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.models.transaction import Posting, Transaction
from src.services.bank_service import BankService
from src.services.coa_service import CoaService
from src.services.tax_return_service import (
    TaxReturnService,
    TaxReturnServiceError,
)
from src.services.transaction_service import TransactionService
from src.validators.bank import BankAccountResponse
from src.validators.tax_return import SalesTaxReturnResponse, SalesTaxReturnRow

ENTITY_ID = uuid.uuid4()
PERIOD_START = date(2026, 10, 1)
PERIOD_END = date(2026, 12, 31)


def _us_entity() -> SimpleNamespace:
    return SimpleNamespace(
        id=ENTITY_ID,
        name="Widgets Inc",
        tax_system="sales_tax",
        jurisdiction="US",
        currency="USD",
    )


def _return(tax_collected: int = 7250) -> SalesTaxReturnResponse:
    return SalesTaxReturnResponse(
        entity_id=ENTITY_ID,
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        rows=[
            SalesTaxReturnRow(
                tax_jurisdiction_id=uuid.uuid4(),
                country="US",
                state="OH",
                label="Ohio",
                rate_bp=725,
                taxable_net=100000,
                tax_collected=tax_collected,
                invoice_count=1,
                credit_note_count=0,
            )
        ],
        total_tax_collected=tax_collected,
        total_taxable_net=100000,
    )


class _Session:
    """Just enough AsyncSession for the create path."""

    def __init__(self) -> None:
        self.added: list = []
        self.commits = 0

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, Transaction) and obj.id is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        self.commits += 1


def _accounts():
    liability = SimpleNamespace(id=uuid.uuid4(), code="2200", name="Sales Tax Payable")
    bank = SimpleNamespace(id=uuid.uuid4(), code="1000", name="Bank")
    return liability, bank


def _bank_response(name: str = "Current") -> BankAccountResponse:
    """The REAL type ``BankService.list_accounts`` answers with.

    ``BankAccountResponse`` has no ``entity_id`` — the field F1 read off it.
    """
    return BankAccountResponse(
        id=uuid.uuid4(),
        name=name,
        currency="USD",
        opening_balance=0,
        current_balance=0,
        is_active=True,
        created_at=datetime(2026, 6, 27, 12, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 6, 27, 12, 0, tzinfo=timezone.utc),
    )


def _wire(
    monkeypatch,
    *,
    tax_collected: int = 7250,
    missing: str | None = None,
    bank_accounts: list | None = None,
):
    liability, bank = _accounts()

    async def fake_get_account(db, code, *, entity_id=None):  # noqa: ANN001
        if code == missing:
            return None
        return {"2200": liability, "1000": bank}.get(code)

    monkeypatch.setattr(
        TaxReturnService,
        "sales_tax_return",
        AsyncMock(return_value=_return(tax_collected=tax_collected)),
    )
    monkeypatch.setattr(
        BankService,
        "list_accounts",
        AsyncMock(return_value=bank_accounts or [_bank_response()]),
    )
    monkeypatch.setattr(CoaService, "get_account_by_code", fake_get_account)
    monkeypatch.setattr(
        TransactionService,
        "_generate_je_reference",
        AsyncMock(return_value="JE-2026-0042"),
    )
    monkeypatch.setattr(
        TransactionService, "post_transaction", AsyncMock()
    )
    return liability, bank


@pytest.mark.asyncio
async def test_the_remittance_drafts_a_balanced_2200_to_bank_entry(monkeypatch) -> None:
    liability, bank = _wire(monkeypatch)
    db = _Session()

    result = await TaxReturnService.create_remittance(
        db,
        entity=_us_entity(),
        period_start=PERIOD_START,
        period_end=PERIOD_END,
    )

    transactions = [obj for obj in db.added if isinstance(obj, Transaction)]
    postings = [obj for obj in db.added if isinstance(obj, Posting)]
    assert len(transactions) == 1 and len(postings) == 2
    transaction = transactions[0]

    # The draft: never posted, stamped with the entity, dated period_end.
    assert transaction.status == "draft"
    assert transaction.entity_id == ENTITY_ID
    assert transaction.effective_date == PERIOD_END
    assert transaction.reference == "JE-2026-0042"
    assert transaction.total_amount == 7250
    assert transaction.currency == "USD"
    assert transaction.description == "Sales tax remittance 2026-10-01..2026-12-31"

    # DR 2200 / CR bank, balanced.
    debit = next(p for p in postings if p.debit_amount)
    credit = next(p for p in postings if p.credit_amount)
    assert (debit.account_id, debit.debit_amount, debit.credit_amount) == (
        liability.id,
        7250,
        0,
    )
    assert (credit.account_id, credit.debit_amount, credit.credit_amount) == (
        bank.id,
        0,
        7250,
    )
    assert sum(p.debit_amount for p in postings) == sum(
        p.credit_amount for p in postings
    )

    # Nothing posted, ever.
    TransactionService.post_transaction.assert_not_called()
    assert db.commits == 1

    assert result.transaction_id == transaction.id
    assert result.total_pence == 7250
    assert result.effective_date == PERIOD_END
    assert [(p.account_code, p.debit_amount, p.credit_amount) for p in result.postings] == [
        ("2200", 7250, 0),
        ("1000", 0, 7250),
    ]


@pytest.mark.asyncio
async def test_a_named_bank_account_of_the_entity_is_accepted(monkeypatch) -> None:
    """F1: naming a valid account must draft, not 500.

    ``_resolve_bank_account`` receives a ``BankAccountResponse`` from the
    bank service; it has no ``entity_id``, so reading one raised
    AttributeError. This test would have failed with that AttributeError
    before the fix (``get_account`` is a real, unpatched call here).
    """
    named = _bank_response("Deposit")
    _wire(monkeypatch, bank_accounts=[named])
    db = _Session()

    result = await TaxReturnService.create_remittance(
        db,
        entity=_us_entity(),
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        bank_account_id=named.id,
    )
    # F1: the scoping argument is the guard — assert it was actually sent.
    call = BankService.list_accounts.await_args
    assert call.kwargs.get("entity_id") is not None
    assert call.kwargs.get("include_inactive") is True

    assert result.total_pence == 7250
    assert [p.account_code for p in result.postings] == ["2200", "1000"]
    assert db.commits == 1


@pytest.mark.asyncio
async def test_a_chart_missing_2200_is_a_422_naming_it(monkeypatch) -> None:
    _wire(monkeypatch, missing="2200")
    db = _Session()

    with pytest.raises(TaxReturnServiceError) as caught:
        await TaxReturnService.create_remittance(
            db,
            entity=_us_entity(),
            period_start=PERIOD_START,
            period_end=PERIOD_END,
        )

    assert caught.value.status_code == 422
    assert "2200" in caught.value.message
    assert db.added == []
    TransactionService.post_transaction.assert_not_called()


@pytest.mark.asyncio
async def test_nothing_is_drafted_when_nothing_was_collected(monkeypatch) -> None:
    _wire(monkeypatch, tax_collected=0)
    db = _Session()

    with pytest.raises(TaxReturnServiceError) as caught:
        await TaxReturnService.create_remittance(
            db,
            entity=_us_entity(),
            period_start=PERIOD_START,
            period_end=PERIOD_END,
        )

    assert caught.value.status_code == 422
    assert "Nothing to remit" in caught.value.message
    assert db.added == []
