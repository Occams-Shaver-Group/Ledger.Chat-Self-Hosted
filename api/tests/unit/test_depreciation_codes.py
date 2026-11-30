"""Issue #18 — depreciation uses the BOOK's accounts, never a UK literal.

The reporter charged depreciation on a US LLC book.  That COA
(``us_llc_accrual``) carries ``1340 Accumulated Depreciation`` and
``6500 Depreciation Expense``; the constructor had the uk_limited_company_vat
template's ``1360`` hardcoded and refused the charge with

    constructor_error: accumulated depreciation contra: account code '1360'
    is not in the COA resolver

The same defect hits every other shipped template (contra 1330/1340/1350)
and any book with its own numbering, so these tests pin the rule: the
constructor resolves the depreciation EXPENSE and the ACCUMULATED
DEPRECIATION contra from the book's own chart of accounts, by the role the
account plays (its name and class), and falls back to the template codes
only when the resolver carries no names (a plain mapping).

The last test reproduces the reported POST end to end: ``orchestrate_message``
on the reporter's US entity must return a preview whose legs are the US
book's accounts — not a ``constructor_error``.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.constructors import CONSTRUCTORS, ConstructorError, resolve_from_coa
from src.constructors.facts import parse_facts
from src.models.account import Account
from src.models.transaction import Transaction
from src.services.orchestrator import orchestrate_message

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATES_DIR = REPO_ROOT / "api" / "src" / "coa_templates"
TEMPLATE_FILES = sorted(TEMPLATES_DIR.glob("*.json"))

#: The reporter's charge: a $2,500 MacBook Pro, $500 residual, 36 months.
#: (250000 - 50000) / 36 = 5555.55… -> 5556 pence, half-up.
MACBOOK_FACTS = {
    "asset_account_code": "1320",
    "cost_pence": 250000,
    "residual_pence": 50000,
    "useful_life_months": 36,
    "period_end_date": "2026-11-30",
    "method": "straight_line",
}


def _template_rows(name: str) -> list[dict]:
    return json.loads((TEMPLATES_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _depreciation(codes, **overrides):
    facts = parse_facts("depreciation", {**MACBOOK_FACTS, **overrides})
    return CONSTRUCTORS["depreciation"](facts, codes)


def _legs(entry) -> list[tuple[str, int, int]]:
    return [(leg.account, leg.debit_amount, leg.credit_amount) for leg in entry.legs]


# ---------------------------------------------------------------------------
# The reported book — us_llc_accrual
# ---------------------------------------------------------------------------


def test_us_book_credits_its_own_accumulated_depreciation() -> None:
    """The exact reported failure: 1360 is absent, 1340 is the contra."""
    codes = resolve_from_coa(_template_rows("us_llc_accrual"))

    entry = _depreciation(codes)

    assert _legs(entry) == [("6500", 5556, 0), ("1340", 0, 5556)]
    assert entry.legs[0].account_class == "Expense (Expense)"
    assert entry.legs[1].account_class == "Asset (FixedAsset)"
    assert entry.derived["monthly_charge_pence"] == 5556


# ---------------------------------------------------------------------------
# Every shipped template — the role, not one template's code
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "template_path", TEMPLATE_FILES, ids=[p.stem for p in TEMPLATE_FILES]
)
def test_every_template_depreciates_into_its_own_accounts(template_path: Path) -> None:
    """Each template names the two role accounts; the constructor must use
    the codes THAT template gives them (1330/1340/1350/1360 all occur)."""
    rows = json.loads(template_path.read_text(encoding="utf-8"))
    accumulated = [
        row
        for row in rows
        if row["name"].strip().lower() == "accumulated depreciation"
        and row["category"] == "Asset"
        and row["type"] == "FixedAsset"
    ]
    expense = [
        row
        for row in rows
        if row["name"].strip().lower() in ("depreciation", "depreciation expense")
        and row["category"] == "Expense"
        and row["type"] == "Expense"
    ]
    assert len(accumulated) == 1, f"{template_path.stem}: one contra account"
    assert len(expense) == 1, f"{template_path.stem}: one depreciation expense"

    # Any FixedAsset that is not the contra itself can hold the cost; the
    # templates do not share asset codes (micro uses 1300 Tangible Fixed
    # Assets, the US book 1320 Equipment, ...).
    asset = next(
        row
        for row in rows
        if row["category"] == "Asset"
        and row["type"] == "FixedAsset"
        and row["code"] != accumulated[0]["code"]
    )
    entry = _depreciation(
        resolve_from_coa(rows), asset_account_code=asset["code"]
    )

    assert entry.legs[0].account == expense[0]["code"]
    assert entry.legs[1].account == accumulated[0]["code"]
    assert entry.legs[0].account != entry.legs[1].account


# ---------------------------------------------------------------------------
# A book with its own numbering (the reporter's P&L showed 5500)
# ---------------------------------------------------------------------------


def test_custom_book_codes_are_found_by_role_not_by_literal() -> None:
    rows = [
        {"code": "1000", "name": "Bank - Checking", "category": "Asset", "type": "Bank"},
        {"code": "1320", "name": "Equipment", "category": "Asset", "type": "FixedAsset"},
        {
            "code": "1590",
            "name": "Accumulated Depreciation",
            "category": "Asset",
            "type": "FixedAsset",
        },
        {
            "code": "5500",
            "name": "Depreciation Expense",
            "category": "Expense",
            "type": "Expense",
        },
    ]

    entry = _depreciation(resolve_from_coa(rows))

    assert _legs(entry) == [("5500", 5556, 0), ("1590", 0, 5556)]


def test_a_book_without_a_contra_account_is_told_what_to_add() -> None:
    """No 1360 and no Accumulated Depreciation account: the error must name
    the missing account in the book's terms, not a magic template code."""
    rows = [
        {"code": "1320", "name": "Equipment", "category": "Asset", "type": "FixedAsset"},
        {
            "code": "5500",
            "name": "Depreciation Expense",
            "category": "Expense",
            "type": "Expense",
        },
    ]

    with pytest.raises(ConstructorError) as err:
        _depreciation(resolve_from_coa(rows))

    message = str(err.value)
    assert "Accumulated Depreciation" in message
    assert "add" in message.lower()


def test_the_asset_account_can_never_be_the_books_contra() -> None:
    """The US guard: 1340 is this book's contra, so it cannot be the asset."""
    codes = resolve_from_coa(_template_rows("us_llc_accrual"))

    with pytest.raises(ConstructorError) as err:
        _depreciation(codes, asset_account_code="1340")

    message = str(err.value)
    assert "cannot be the accumulated depreciation contra" in message
    assert "1340" in message


def test_plain_mapping_keeps_the_legacy_canonical_codes() -> None:
    """A caller that builds a plain dict (no names) is unchanged."""
    codes = {
        "1320": "Asset (FixedAsset)",
        "6500": "Expense (Expense)",
        "1360": "Asset (FixedAsset)",
    }

    assert _legs(_depreciation(codes)) == [("6500", 5556, 0), ("1360", 0, 5556)]


# ---------------------------------------------------------------------------
# The reported POST — orchestrate_message on the US entity
# ---------------------------------------------------------------------------


def _account(code: str, name: str, category: str, type_: str) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=name,
        category=category,
        type=type_,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


def _result(*, scalar=None, scalars=None) -> MagicMock:
    result = MagicMock()
    result.scalar_one_or_none.return_value = scalar
    result.scalars.return_value.all.return_value = scalars if scalars is not None else []
    return result


@pytest.mark.asyncio
async def test_orchestrate_depreciation_on_the_reporter_us_book() -> None:
    accounts = [
        _account(row["code"], row["name"], row["category"], row["type"])
        for row in _template_rows("us_llc_accrual")
    ]
    by_code = {account.code: account for account in accounts}
    entity_id = uuid.uuid4()

    db = AsyncMock()
    added: list = []

    def _add(obj) -> None:
        added.append(obj)

    async def _flush() -> None:
        for obj in added:
            if isinstance(obj, Transaction) and obj.id is None:
                obj.id = uuid.uuid4()

    db.add = _add
    db.flush = _flush
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.get = AsyncMock(return_value=SimpleNamespace(currency="USD"))
    db.execute.side_effect = [
        _result(scalars=accounts),  # list_accounts for the entity
        _result(scalar=by_code["6500"]),  # Dr depreciation expense
        _result(scalar=by_code["1340"]),  # Cr accumulated depreciation
        _result(scalar=None),  # idempotency check
        _result(scalars=[by_code["6500"], by_code["1340"]]),  # validate accounts
    ]

    async def transport(system_prompt: str, user_message: str) -> str:
        return (
            '{"skill_id": "depreciation", "facts": {'
            '"asset_account_code": "1320", "cost_pence": 250000, '
            '"residual_pence": 50000, "useful_life_months": 36, '
            '"period_end_date": "2026-11-30", "method": "straight_line"}}'
        )

    result = await orchestrate_message(
        db,
        "Post the first month's depreciation on the MacBook Pro",
        entity_id=entity_id,
        llm=transport,
    )

    assert result.status == "preview", result.error
    assert result.skill_id == "depreciation"
    assert [(leg.code, leg.debit_pence, leg.credit_pence) for leg in result.legs] == [
        ("6500", 5556, 0),
        ("1340", 0, 5556),
    ]
    assert result.total_pence == 5556
    # USD, the entity's currency — not the legacy GBP default.
    assert result.formance_preview == [
        {"source": "1340", "destination": "6500", "amount": "55.56", "asset": "USD/2"}
    ]
