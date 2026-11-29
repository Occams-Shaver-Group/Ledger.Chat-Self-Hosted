"""F4: chat/MCP money is printed in the active company's currency.

``format_pence`` defaults to GBP, and the chat executor called it with no
currency and hard-coded ``£0.00`` in two places. ``ToolExecutor.execute`` now
resolves the single active entity once per request and points a context
variable at its currency; every money cell goes through ``_money``.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.account import Account
from src.models.transaction import Transaction
from src.services.tool_executor import ToolExecutor

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


def _db() -> AsyncMock:
    db = AsyncMock()
    db.add = MagicMock()
    return db


def _tx(currency: str = "USD") -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0001",
        description="Consulting sale",
        currency=currency,
        status="posted",
        total_amount=1_200_00,
        effective_date=date(2026, 11, 20),
        created_at=NOW,
        updated_at=NOW,
    )


def _entity(currency: str):
    return SimpleNamespace(id=uuid.uuid4(), currency=currency)


@pytest.mark.asyncio
async def test_gl_list_transactions_prints_the_active_currency() -> None:
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=_entity("USD")),
    ), patch(
        "src.services.transaction_service.TransactionService.list_transactions",
        AsyncMock(return_value=([_tx("USD")], 1)),
    ):
        result = await ToolExecutor.execute(
            _db(), "gl.list_transactions", {"limit": 10}
        )

    assert result["success"] is True
    formatted = result["result"]["formatted"]
    assert "$1,200.00" in formatted
    assert "£" not in formatted


@pytest.mark.asyncio
async def test_gl_list_transactions_without_an_entity_is_unchanged_gbp() -> None:
    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=None),
    ), patch(
        "src.services.transaction_service.TransactionService.list_transactions",
        AsyncMock(return_value=([_tx("GBP")], 1)),
    ):
        result = await ToolExecutor.execute(_db(), "gl.list_transactions", {})

    assert "£1,200.00" in result["result"]["formatted"]
    assert "$" not in result["result"]["formatted"]


@pytest.mark.asyncio
async def test_a_zero_report_line_is_the_active_currency_not_a_literal_pound() -> None:
    account = Account(
        id=uuid.uuid4(),
        code="4000",
        name="Sales",
        category="Revenue",
        type="Revenue",
        is_active=True,
    )
    db = MagicMock()
    db.execute = AsyncMock(return_value=SimpleNamespace(scalar=lambda: 0))

    with patch(
        "src.services.entity_service.get_active_entity",
        AsyncMock(return_value=_entity("USD")),
    ), patch(
        "src.services.coa_service.CoaService.list_accounts",
        AsyncMock(return_value=[account]),
    ):
        result = await ToolExecutor.execute(
            db,
            "report.run",
            {
                "report_type": "profit_and_loss",
                "start_date": "2026-11-01",
                "end_date": "2026-11-30",
            },
        )

    formatted = result["result"]["formatted"]
    assert "$0.00" in formatted
    assert "£0.00" not in formatted
    assert "£" not in formatted
