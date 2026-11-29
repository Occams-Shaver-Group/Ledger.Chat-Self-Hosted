"""G3: the live prompt and the orchestrator's messages follow the entity.

``llm_router._build_system_prompt`` is dead (``route()`` uses the assembler),
so the live wording is checked here: the assembler teaches integer MINOR units
instead of pounds, and the messages that quote an amount use the entity's
symbol (``currency.symbol_for``).
"""

from __future__ import annotations

import uuid
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.services.orchestrator import (
    _entity_currency,
    _format_money,
    _preview_chat_sale,
)
from src.services.prompt_assembler import assemble_system_prompt


def test_the_live_prompt_is_currency_agnostic() -> None:
    prompt = assemble_system_prompt([], [], 5, mode="routing")

    assert "INTEGER MINOR UNITS" in prompt
    assert "5000 = 50.00" in prompt
    assert "£" not in prompt
    assert "PENCE for GBP" not in prompt
    assert "GBP/2" not in prompt


def test_format_money_uses_the_entitys_symbol() -> None:
    assert _format_money(123_456, "USD") == "$1,234.56"
    assert _format_money(123_456, "EUR") == "€1,234.56"
    assert _format_money(123_456, "GBP") == "£1,234.56"
    assert _format_money(-500, "USD") == "-$5.00"
    assert _format_money(None, "USD") == "amount unknown"


@pytest.mark.asyncio
async def test_entity_currency_reads_the_scope_and_defaults_to_gbp() -> None:
    entity_id = uuid.uuid4()
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(currency="USD"))

    assert await _entity_currency(db, entity_id) == "USD"
    assert await _entity_currency(db, None) == "GBP"


@pytest.mark.asyncio
async def test_an_invalid_sale_amount_is_quoted_in_the_entitys_symbol() -> None:
    entity_id = uuid.uuid4()
    db = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(currency="USD"))
    facts = SimpleNamespace(
        lines=None,
        invoice_date=date(2026, 11, 29),
        due_date=None,
        invoice_ref=None,
        net_pence=0,
        vat_rate="20%",
        description="Consulting",
    )

    result = await _preview_chat_sale(
        db,
        facts,
        scope_id=entity_id,
        contact_id=uuid.uuid4(),
        contact_obj=SimpleNamespace(payment_terms="Net 30"),
        contact_payload=None,
        blocked_by_similarity=False,
        best_similar=None,
        captured_name="Acme",
        suggested_counterparty=None,
    )

    assert result.status == "error"
    assert result.error["type"] == "invalid_amount"
    assert "$1,000" in result.error["message"]
    assert "£" not in result.error["message"]
