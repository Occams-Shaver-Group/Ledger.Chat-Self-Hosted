"""F63-6 A — the framework table changes words, never numbers.

The P&L labels are pinned per framework, the fallbacks are pinned, and the
same transactions run under all three frameworks must produce identical
totals: a framework is a language, not an accounting policy.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.account import Account
from src.models.transaction import Posting, Transaction
from src.services.report_presentation import (
    DEFAULT_FRAMEWORK,
    FRAMEWORK_LABELS,
    FRAMEWORKS,
    labels_for,
)
from src.services.report_service import ReportService
from src.validators.report import ReportRunRequest

NOW = datetime(2026, 6, 27, 12, 0, 0, tzinfo=timezone.utc)
TODAY = date(2026, 6, 27)

# The contract's table, written out by hand: a typo in the module fails here.
EXPECTED_PL_LABELS = {
    "uk-gaap": {
        "revenue": "Turnover",
        "direct_costs": "Cost of Sales",
        "expenses": "Administrative Expenses",
        "gross_profit": "Gross Profit",
        "net_profit": "Net Profit",
    },
    "us-gaap": {
        "revenue": "Revenue",
        "direct_costs": "Cost of Revenue",
        "expenses": "Operating Expenses",
        "gross_profit": "Gross Profit",
        "net_profit": "Net Income",
    },
    "ifrs": {
        "revenue": "Revenue",
        "direct_costs": "Cost of Sales",
        "expenses": "Operating Expenses",
        "gross_profit": "Gross Profit",
        "net_profit": "Profit for the Period",
    },
}

EXPECTED_EQUITY = {
    "uk-gaap": "Capital and Reserves",
    "us-gaap": "Stockholders' Equity",
    "ifrs": "Equity",
}


# ---------------------------------------------------------------------------
# Helpers — a fake session whose db.get returns the entity and whose
# db.execute returns the same transactions for every query.
# ---------------------------------------------------------------------------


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


def _posting(posting_id, account, debit=0, credit=0) -> Posting:
    p = Posting(
        id=posting_id,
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
        reference="JE-TEST",
        description="P&L fixture",
        status="posted",
        effective_date=TODAY,
        created_at=NOW,
        updated_at=NOW,
    )
    for p in postings:
        p.transaction_id = txn.id
        txn.postings.append(p)
    return txn


def _entity(framework: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Test Trading Ltd",
        framework=framework,
        accounting_basis="accrual",
        fiscal_year_start="04-06",
        jurisdiction="GB",
        tax_system="vat",
    )


def _db(transactions: list[Transaction], entity: SimpleNamespace) -> AsyncMock:
    result = MagicMock()
    result.scalars.return_value.all.return_value = transactions
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    db.get = AsyncMock(return_value=entity)
    return db


def _pl_transactions() -> list[Transaction]:
    bank = _account("1000", "Bank", "Asset", "Bank")
    revenue = _account("4000", "Sales", "Revenue", "Revenue")
    direct = _account("5000", "Materials", "Expense", "DirectCost")
    expense = _account("5210", "Rent", "Expense", "Expense")
    return [
        _transaction([
            _posting(uuid.uuid4(), bank, debit=100_000_00),
            _posting(uuid.uuid4(), revenue, credit=100_000_00),
        ]),
        _transaction([
            _posting(uuid.uuid4(), direct, debit=30_000_00),
            _posting(uuid.uuid4(), bank, credit=30_000_00),
        ]),
        _transaction([
            _posting(uuid.uuid4(), expense, debit=10_000_00),
            _posting(uuid.uuid4(), bank, credit=10_000_00),
        ]),
    ]


def _pl_request(entity_id: uuid.UUID) -> ReportRunRequest:
    return ReportRunRequest(
        template_name="profit_and_loss",
        start_date=date(2026, 4, 6),
        end_date=date(2026, 6, 30),
        entity_id=entity_id,
    )


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("framework", FRAMEWORKS)
def test_labels_for_returns_the_contract_table(framework: str) -> None:
    labels = labels_for(framework)

    for key, expected in EXPECTED_PL_LABELS[framework].items():
        assert labels[key] == expected
    assert labels["equity"] == EXPECTED_EQUITY[framework]


@pytest.mark.parametrize("unknown", [None, "", "  ", "fr-gaap", "UK-GAAP-x"])
def test_unknown_framework_falls_back_to_uk_gaap(unknown) -> None:
    assert labels_for(unknown) == FRAMEWORK_LABELS[DEFAULT_FRAMEWORK]
    assert labels_for(unknown)["revenue"] == "Turnover"


def test_a_known_framework_is_case_insensitive() -> None:
    assert labels_for("US-GAAP")["net_profit"] == "Net Income"


def test_labels_for_returns_a_copy() -> None:
    labels = labels_for("us-gaap")
    labels["revenue"] = "MUTATED"

    assert FRAMEWORK_LABELS["us-gaap"]["revenue"] == "Revenue"
    assert labels_for("us-gaap")["revenue"] == "Revenue"


# ---------------------------------------------------------------------------
# run_pl under each framework — same numbers, different words
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.asyncio
async def test_run_pl_uses_the_framework_labels(framework: str) -> None:
    entity = _entity(framework)
    db = _db(_pl_transactions(), entity)

    report = await ReportService.run_pl(db, _pl_request(entity.id), entity_id=entity.id)

    assert report.report_type == "profit_and_loss"
    assert report.revenue.section_name == EXPECTED_PL_LABELS[framework]["revenue"]
    assert (
        report.direct_costs.section_name
        == EXPECTED_PL_LABELS[framework]["direct_costs"]
    )
    assert report.expenses.section_name == EXPECTED_PL_LABELS[framework]["expenses"]
    assert report.gross_profit_label == EXPECTED_PL_LABELS[framework]["gross_profit"]
    assert report.net_profit_label == EXPECTED_PL_LABELS[framework]["net_profit"]
    assert report.framework == framework
    assert report.basis == "accrual"


@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.asyncio
async def test_the_totals_are_identical_under_every_framework(framework: str) -> None:
    entity = _entity(framework)
    db = _db(_pl_transactions(), entity)
    report = await ReportService.run_pl(db, _pl_request(entity.id), entity_id=entity.id)

    # The same postings, whatever the words: 1000 - 300 = 700 - 100 = 600.
    assert report.revenue.subtotal == 100_000_00
    assert report.direct_costs.subtotal == 30_000_00
    assert report.gross_profit == 70_000_00
    assert report.expenses.subtotal == 10_000_00
    assert report.net_profit == 60_000_00
    # And the line amounts are the same accounts, unchanged.
    assert [line.amount for line in report.revenue.accounts] == [100_000_00]
    assert [line.amount for line in report.expenses.accounts] == [10_000_00]


@pytest.mark.parametrize("framework", FRAMEWORKS)
@pytest.mark.asyncio
async def test_run_bs_names_equity_in_the_framework(framework: str) -> None:
    entity = _entity(framework)
    db = _db([], entity)
    request = ReportRunRequest(
        template_name="balance_sheet",
        start_date=date(2026, 6, 27),
        end_date=date(2026, 6, 27),
        entity_id=entity.id,
    )

    report = await ReportService.run_bs(db, request, entity_id=entity.id)

    assert report.equity.section_name == EXPECTED_EQUITY[framework]
    assert report.total_assets == 0
    assert report.total_liabilities_and_equity == 0
    assert report.balanced is True
