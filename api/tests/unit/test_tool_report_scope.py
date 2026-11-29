"""F63-6 H2 — chat/MCP ``report.run`` goes through the report service.

Before this, ``_direct_pl`` / ``_direct_bs`` / ``_direct_aging`` summed
postings themselves: no entity scope, no basis gate, no framework labels. A
cash entity's chat user got accrual figures pooled across EVERY entity.

The three now call ``ReportService`` with the active entity's id — the same
call the REST endpoint makes — so the numbers are equal by construction and
a cash book is refused instead of silently restated.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from src.config.database import get_db
from src.index import app
from src.models.account import Account
from src.models.transaction import Posting, Transaction
from src.services.formatting import format_pence
from src.services.tool_executor import ToolExecutor

NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)
TODAY = date(2026, 6, 27)
PERIOD = {"start_date": "2026-04-06", "end_date": "2026-06-30"}


def _entity(basis: str = "accrual", framework: str = "uk-gaap") -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Test Trading Ltd",
        is_active=True,
        framework=framework,
        accounting_basis=basis,
        fiscal_year_start="04-06",
        jurisdiction="GB",
        tax_system="vat",
        currency="GBP",
    )


def _account(code: str, name: str, category: str, type_: str) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=name,
        category=category,
        type=type_,
        parent_id=None,
        vat_rate=None,
        is_active=True,
    )


def _posting(account: Account, debit: int = 0, credit: int = 0) -> Posting:
    p = Posting(
        id=uuid.uuid4(),
        account_id=account.id,
        debit_amount=debit,
        credit_amount=credit,
        created_at=NOW,
    )
    p.account = account
    return p


def _transaction(postings: list[Posting]) -> Transaction:
    txn = Transaction(
        id=uuid.uuid4(),
        reference="JE-CHAT",
        description="chat report fixture",
        status="posted",
        effective_date=TODAY,
        created_at=NOW,
        updated_at=NOW,
    )
    for p in postings:
        p.transaction_id = txn.id
        txn.postings.append(p)
    return txn


def _transactions() -> list[Transaction]:
    bank = _account("1000", "Bank", "Asset", "Bank")
    revenue = _account("4000", "Sales", "Revenue", "Revenue")
    expense = _account("5210", "Rent", "Expense", "Expense")
    return [
        _transaction(
            [_posting(bank, debit=100_000_00), _posting(revenue, credit=100_000_00)]
        ),
        _transaction(
            [_posting(expense, debit=10_000_00), _posting(bank, credit=10_000_00)]
        ),
    ]


class _FakeDb:
    """Answers the entity lookup, the transaction query and ``get``."""

    def __init__(self, entity: SimpleNamespace) -> None:
        self.entity = entity
        self.transactions = _transactions()
        self.statements: list[str] = []
        self.get = AsyncMock(return_value=entity)

    async def execute(self, stmt):
        sql = str(stmt)
        self.statements.append(sql)
        table = sql.lower().split("from ", 1)[1].split()[0]
        if table == "transactions":
            rows = self.transactions
        elif table == "entities":
            rows = [self.entity]
        else:
            rows = []
        result = MagicMock()
        result.scalars.return_value.all.return_value = rows
        result.scalars.return_value.first.return_value = None
        result.scalar_one_or_none.return_value = self.entity
        result.all.return_value = []
        return result


def _client(db: _FakeDb) -> AsyncClient:
    app.dependency_overrides[get_db] = lambda: db
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _rest(db: _FakeDb, template: str) -> dict:
    async with _client(db) as client:
        try:
            response = await client.post(
                "/api/v1/reports/run",
                json={
                    "template_name": template,
                    **PERIOD,
                    "entity_id": str(db.entity.id),
                },
            )
        finally:
            app.dependency_overrides.pop(get_db, None)
    assert response.status_code == 200, response.text
    return response.json()["report"]


async def _chat(db: _FakeDb, report_type: str) -> dict:
    """The tool's own envelope, exactly as chat_service reads it."""
    return await ToolExecutor.execute(
        db, "report.run", {"report_type": report_type, **PERIOD}
    )


def _formatted(result: dict) -> str:
    assert result["success"] is True, result
    return result["result"]["formatted"]


@pytest.mark.asyncio
async def test_the_chat_pl_shows_the_rest_pls_numbers() -> None:
    entity = _entity()
    rest = await _rest(_FakeDb(entity), "profit_and_loss")
    formatted = _formatted(await _chat(_FakeDb(entity), "profit_and_loss"))

    assert format_pence(rest["revenue"]["subtotal"], "GBP") in formatted
    assert format_pence(rest["direct_costs"]["subtotal"], "GBP") in formatted
    assert format_pence(rest["expenses"]["subtotal"], "GBP") in formatted
    assert format_pence(rest["gross_profit"], "GBP") in formatted
    assert format_pence(rest["net_profit"], "GBP") in formatted
    # 100,000 - 10,000 = 90,000 — the same postings, the same answer.
    assert format_pence(rest["net_profit"], "GBP") == "£90,000.00"


@pytest.mark.asyncio
async def test_the_chat_bs_shows_the_rest_bs_numbers() -> None:
    entity = _entity()
    rest = await _rest(_FakeDb(entity), "balance_sheet")
    formatted = _formatted(await _chat(_FakeDb(entity), "balance_sheet"))

    assert format_pence(rest["total_assets"], "GBP") in formatted
    assert format_pence(rest["total_liabilities"], "GBP") in formatted
    assert (
        format_pence(rest["total_liabilities_and_equity"], "GBP") in formatted
    )


@pytest.mark.asyncio
async def test_the_chat_pl_is_scoped_to_the_active_entity() -> None:
    db = _FakeDb(_entity())
    await _chat(db, "profit_and_loss")

    transaction_queries = [
        sql for sql in db.statements if "from transactions" in sql.lower()
    ]
    assert transaction_queries, "the report must query the ledger"
    assert any(
        "transactions.entity_id" in sql for sql in transaction_queries
    ), "an entity-scoped report filters on entity_id"


@pytest.mark.asyncio
async def test_a_cash_entitys_chat_pl_is_the_settlement_view() -> None:
    """F64-1: chat gets the cash P&L, and it says so in the answer."""
    db = _FakeDb(_entity(basis="cash"))
    formatted = _formatted(await _chat(db, "profit_and_loss"))

    assert "TURNOVER" in formatted
    assert "NET PROFIT" in formatted
    # The label and the bridge are what make it distinguishable from an
    # accrual answer on the same book.
    assert "Cash basis — settlement view" in formatted
    assert "Accrual net profit" in formatted
    assert "Cash adjustment" in formatted


@pytest.mark.asyncio
async def test_a_cash_entitys_chat_bs_and_aging_are_refused() -> None:
    for report_type in ("balance_sheet", "aged_receivables", "aged_payables"):
        result = await _chat(_FakeDb(_entity(basis="cash")), report_type)
        assert result["success"] is False, report_type
        assert "Cash-basis" in result["error"]
        assert "is not available" in result["error"]


@pytest.mark.asyncio
async def test_an_accrual_entity_still_gets_its_report() -> None:
    formatted = _formatted(await _chat(_FakeDb(_entity()), "profit_and_loss"))
    assert "TURNOVER" in formatted
    assert "NET PROFIT" in formatted


@pytest.mark.asyncio
async def test_chat_trial_balance_goes_through_the_service(monkeypatch) -> None:
    """A trial balance is basis-independent, so it must still work — through
    ReportService, scoped to the entity. The direct path it replaced summed
    every entity's postings and referenced an unimported ``Transaction``
    (NameError), so this also proves that dead code is gone."""
    from src.services import tool_executor as te
    from src.services.report_service import ReportService

    entity = _entity(basis="cash")  # allowed: TB does not depend on the basis
    seen: dict = {}
    db = _FakeDb(entity)

    async def fake_run_tb(db_, data, entity_id=None):
        seen["entity_id"] = entity_id
        return SimpleNamespace(
            accounts=[], total_debits=0, total_credits=0, basis="cash"
        )

    monkeypatch.setattr(ReportService, "run_tb", fake_run_tb)
    result = await te._report_run(
        db, {"report_type": "trial_balance", **PERIOD}
    )
    assert seen["entity_id"] == entity.id
    assert "formatted" in result, result
