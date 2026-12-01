"""F66 — the advice path grounds the answer in the entity's own COA."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services import advice_service


def _entity(**overrides):
    values = {
        "id": uuid.uuid4(),
        "name": "DEMO — US Inc.",
        "legal_type": "llc",
        "jurisdiction": "US",
        "country": "United States",
        "tax_system": "states",
        "framework": "us-gaap",
        "accounting_basis": "accrual",
        "currency": "USD",
        "fiscal_year_start": "01-01",
        "vat_registered": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _account(code: str, name: str, category: str):
    return SimpleNamespace(code=code, name=name, category=category)


def test_render_context_includes_entity_framework_and_coa() -> None:
    context = advice_service.render_context(
        _entity(),
        [("US", "OH", "Ohio", 575)],
        [
            _account("1000", "Cash", "asset"),
            _account("4000", "Sales", "income"),
        ],
    )

    assert "Reporting framework: us-gaap" in context
    assert "Jurisdiction: US" in context
    assert "US OH: Ohio (5.75%)" in context
    assert "1000\tCash\t[asset]" in context
    assert "4000\tSales\t[income]" in context


def test_render_context_without_an_entity_uses_the_global_chart() -> None:
    context = advice_service.render_context(
        None, [], [_account("5000", "Rent", "expense")]
    )

    assert "No single entity is selected" in context
    assert "5000\tRent\t[expense]" in context


def test_system_prompt_carries_the_refusal_and_the_context() -> None:
    context = advice_service.render_context(_entity(), [], [])
    prompt = advice_service.build_system_prompt(context)

    assert advice_service.REFUSAL in prompt
    assert "Use only the accounts listed" in prompt
    assert "Reporting framework: us-gaap" in prompt


@pytest.mark.asyncio
async def test_answer_question_injects_the_entity_and_coa(monkeypatch) -> None:
    entity = _entity(tax_system="none")
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)
    accounts = [_account("1000", "Cash", "asset")]

    monkeypatch.setattr(
        advice_service.CoaService,
        "list_accounts",
        AsyncMock(return_value=accounts),
    )
    captured: dict = {}

    async def _fake_call_llm(system_prompt: str, user_message: str) -> str:
        captured["system"] = system_prompt
        captured["user"] = user_message
        return "Use account 1000 for cash."

    monkeypatch.setattr(advice_service, "call_llm", _fake_call_llm)

    answer = await advice_service.answer_question(
        db, entity.id, "How should I set up my COA?"
    )

    assert answer == "Use account 1000 for cash."
    assert "1000\tCash\t[asset]" in captured["system"]
    assert "us-gaap" in captured["system"]
    assert captured["user"] == "How should I set up my COA?"
