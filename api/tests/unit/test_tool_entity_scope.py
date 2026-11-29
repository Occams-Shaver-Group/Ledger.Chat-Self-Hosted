"""G2: chat/MCP money tools write into the active entity's book.

``gl.record_expense/income/transfer/journal`` created unscoped GBP transactions
inside a USD deployment, so the rows belonged to no book and read in pounds.
They now resolve the single active entity once and carry its id and currency;
``bank.add_account`` no longer defaults to GBP (and its import named a module
that does not exist). No entity keeps the legacy unscoped GBP behaviour.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.services.tool_executor import (
    _bank_add_account,
    _gl_journal_entry,
    _gl_record_expense,
)


def _entity(currency: str = "USD") -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), currency=currency)


# ---------------------------------------------------------------------------
# bank.add_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bank_add_account_on_a_usd_deployment_is_usd_and_stamped() -> None:
    entity = _entity("USD")
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.bank_service.BankService.create_account",
        AsyncMock(return_value=MagicMock()),
    ) as create:
        await _bank_add_account(AsyncMock(), {"name": "Chase Business Checking"})

    data = create.await_args.args[1]
    assert data.currency == "USD"
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_bank_add_account_keeps_an_explicit_currency() -> None:
    entity = _entity("USD")
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.bank_service.BankService.create_account",
        AsyncMock(return_value=MagicMock()),
    ) as create:
        await _bank_add_account(
            AsyncMock(), {"name": "Euro account", "currency": "eur"}
        )

    assert create.await_args.args[1].currency == "EUR"


@pytest.mark.asyncio
async def test_bank_add_account_without_an_entity_keeps_gbp_and_legacy_scope() -> None:
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.bank_service.BankService.create_account",
        AsyncMock(return_value=MagicMock()),
    ) as create:
        await _bank_add_account(AsyncMock(), {"name": "Legacy"})

    assert create.await_args.args[1].currency == "GBP"
    assert create.await_args.kwargs["entity_id"] is None


# ---------------------------------------------------------------------------
# gl.record_expense / gl.journal_entry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_expense_is_stamped_with_the_entity_and_its_currency() -> None:
    entity = _entity("USD")
    created = MagicMock(id=uuid.uuid4())

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.coa_service.CoaService.get_account_by_code",
        AsyncMock(return_value=MagicMock(id=uuid.uuid4())),
    ), patch(
        "src.services.coa_service.CoaService.list_accounts",
        AsyncMock(return_value=[MagicMock(id=uuid.uuid4(), category="Asset", type="Bank")]),
    ), patch(
        "src.services.contact_service.resolve_counterparty",
        AsyncMock(return_value=(MagicMock(id=uuid.uuid4()), False)),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ) as create, patch(
        "src.services.tool_executor._post_with_approval",
        AsyncMock(return_value=MagicMock(id=created.id)),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(created.id)})),
    ):
        await _gl_record_expense(
            AsyncMock(),
            {"description": "Laptop", "amount": 150_000, "contact": "cash"},
            user_id=uuid.uuid4(),
        )

    data = create.await_args.args[1]
    assert data.currency == "USD"
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_journal_entry_is_stamped_with_the_entity_and_its_currency() -> None:
    entity = _entity("EUR")
    created = MagicMock(id=uuid.uuid4())

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=entity),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ) as create, patch(
        "src.services.tool_executor._post_with_approval",
        AsyncMock(return_value=MagicMock(id=created.id)),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(created.id)})),
    ):
        await _gl_journal_entry(
            AsyncMock(),
            {
                "description": "Accrual",
                "postings": [
                    {"account_id": str(uuid.uuid4()), "debit_amount": 1_000},
                    {"account_id": str(uuid.uuid4()), "credit_amount": 1_000},
                ],
            },
            user_id=uuid.uuid4(),
        )

    data = create.await_args.args[1]
    assert data.currency == "EUR"
    assert create.await_args.kwargs["entity_id"] == entity.id


@pytest.mark.asyncio
async def test_a_journal_entry_without_an_entity_stays_legacy_gbp() -> None:
    created = MagicMock(id=uuid.uuid4())

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.transaction_service.TransactionService.create_transaction",
        AsyncMock(return_value=created),
    ) as create, patch(
        "src.services.tool_executor._post_with_approval",
        AsyncMock(return_value=MagicMock(id=created.id)),
    ), patch(
        "src.services.transaction_service.TransactionService._transaction_to_response",
        MagicMock(return_value=MagicMock(model_dump=lambda: {"id": str(created.id)})),
    ):
        await _gl_journal_entry(
            AsyncMock(),
            {
                "description": "Legacy accrual",
                "postings": [
                    {"account_id": str(uuid.uuid4()), "debit_amount": 1_000},
                    {"account_id": str(uuid.uuid4()), "credit_amount": 1_000},
                ],
            },
            user_id=uuid.uuid4(),
        )

    data = create.await_args.args[1]
    assert data.currency == "GBP"
    assert create.await_args.kwargs["entity_id"] is None
