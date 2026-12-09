"""F63-3 — the three new charts (US LLC, US C-corp, generic EU/IFRS).

The chart rules are the ones a loaded template must satisfy for real: codes
unique and inside their category's range, types from the fixed set, and
``1000``/``3000`` present because creation's optional opening balance posts to
exactly those two accounts.

The US charts deliberately have no input-tax-recovery account: sales tax paid
is a cost, not a credit. The EU chart does have one (``2220 Input VAT``),
because VAT is recoverable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.models.account import CATEGORY_CODE_RANGES, VALID_TYPES

TEMPLATES_DIR = Path(__file__).resolve().parents[2] / "src" / "coa_templates"
US_LLC = "us_llc_accrual"
US_CCORP = "us_c_corp_accrual"
EU = "eu_generic_ifrs"
NEW_TEMPLATES = (US_LLC, US_CCORP, EU)


def load(name: str) -> list[dict]:
    return json.loads((TEMPLATES_DIR / f"{name}.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", NEW_TEMPLATES)
def test_template_parses_and_has_the_contract_account_count(name: str) -> None:
    accounts = load(name)
    assert isinstance(accounts, list)
    # F64-3b added the realised-FX pair (+2); the cutover's clearing pair
    # (1150/3200) adds two more.
    assert 45 <= len(accounts) <= 61


@pytest.mark.parametrize("name", NEW_TEMPLATES)
def test_codes_are_unique_and_numeric(name: str) -> None:
    codes = [account["code"] for account in load(name)]
    assert len(codes) == len(set(codes))
    assert all(code.isdigit() and len(code) == 4 for code in codes)


@pytest.mark.parametrize("name", NEW_TEMPLATES)
def test_every_code_is_inside_its_category_range(name: str) -> None:
    for account in load(name):
        low, high = CATEGORY_CODE_RANGES[account["category"]]
        assert low <= int(account["code"]) <= high, account


@pytest.mark.parametrize("name", NEW_TEMPLATES)
def test_every_type_is_one_of_the_fixed_set(name: str) -> None:
    for account in load(name):
        assert account["type"] in VALID_TYPES, account


@pytest.mark.parametrize("name", NEW_TEMPLATES)
def test_every_template_has_the_bank_and_equity_accounts(name: str) -> None:
    """Creation's opening balance posts to 1000 (asset) and 3000 (equity)."""
    by_code = {account["code"]: account for account in load(name)}
    assert by_code["1000"]["type"] == "Bank"
    assert by_code["1000"]["category"] == "Asset"
    assert by_code["3000"]["type"] == "Equity"
    assert by_code["3000"]["category"] == "Equity"


@pytest.mark.parametrize("name", NEW_TEMPLATES)
def test_vat_rate_is_null_outside_the_uk_vocabulary(name: str) -> None:
    """These charts carry no default UK rate label; VAT rates are F63-4's."""
    for account in load(name):
        assert account["vat_rate"] is None, account


def _names(name: str) -> dict[str, str]:
    return {account["code"]: account["name"] for account in load(name)}


def _assert_no_vat_recovery(name: str) -> None:
    for account in load(name):
        lowered = account["name"].lower()
        assert "vat" not in lowered, account
        assert "input tax" not in lowered, account


def test_us_llc_chart_speaks_us_terminology_and_has_sales_tax_payable() -> None:
    names = _names(US_LLC)
    assert names["1100"] == "Accounts Receivable"
    assert names["1200"] == "Inventory"
    assert names["2000"] == "Accounts Payable"
    assert names["3000"] == "Owner's Capital"
    assert names["2200"] == "Sales Tax Payable"
    _assert_no_vat_recovery(US_LLC)


def test_us_c_corp_chart_has_common_stock_and_income_tax_expense() -> None:
    names = _names(US_CCORP)
    assert names["3000"] == "Common Stock"
    assert names["3020"] == "Retained Earnings"
    income_tax = next(
        account for account in load(US_CCORP) if account["name"] == "Income Tax Expense"
    )
    low, high = CATEGORY_CODE_RANGES["Expense"]
    assert low <= int(income_tax["code"]) <= high
    assert names["2200"] == "Sales Tax Payable"
    _assert_no_vat_recovery(US_CCORP)


def test_s_corp_and_sole_prop_share_the_llc_chart() -> None:
    """Resolution, not a chart assertion: both are pass-throughs."""
    from src.services.jurisdiction_profiles import resolve_template_name

    assert resolve_template_name("US", "s_corp", True) == US_LLC
    assert resolve_template_name("US", "sole_prop", False) == US_LLC


def test_eu_chart_has_output_and_recoverable_input_vat() -> None:
    by_code = {account["code"]: account for account in load(EU)}
    assert by_code["2210"]["name"] == "Output VAT"
    assert by_code["2210"]["category"] == "Liability"
    assert by_code["2220"]["name"] == "Input VAT"
    assert by_code["2220"]["category"] == "Liability"


def test_eu_chart_is_ifrs_terminology() -> None:
    names = _names(EU)
    assert names["1100"] == "Trade Receivables"
    assert names["2000"] == "Trade Payables"
    assert names["1200"] == "Inventories"
    assert names["3000"] == "Share Capital"
