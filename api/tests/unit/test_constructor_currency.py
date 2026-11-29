"""F63-5 E — the constructors and the dispatcher carry the entity currency.

``transaction.currency or "GBP"`` is the real posting path; this iteration
only stops the Formance PREVIEW from saying GBP for a USD company. The
default must keep every pre-F63 call byte-identical — a test that asserts no
amount moves is in here too.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.constructors import (
    CONSTRUCTORS,
    ConstructorError,
    construct,
    resolve_from_coa,
)
from src.constructors.entry_constructors import sales_invoice
from src.constructors.facts import parse_facts

VAT_TEMPLATE = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "coa_templates"
    / "uk_limited_company_vat.json"
)


def _codes() -> dict[str, str]:
    return resolve_from_coa(json.loads(VAT_TEMPLATE.read_text(encoding="utf-8")))


def _sale():
    return parse_facts(
        "sales-invoice",
        {
            "customer_name": "Acme Ltd",
            "invoice_ref": "INV-1001",
            "invoice_date": "2026-01-10",
            "lines": [
                {
                    "description": "Website design",
                    "net_pence": 100_000,
                    "vat_rate": "20%",
                    "revenue_account_code": "4000",
                }
            ],
        },
    )


def test_sales_invoice_puts_usd_in_every_formance_posting() -> None:
    entry = sales_invoice(_sale(), _codes(), currency="USD")

    assert entry.formance_postings
    assert all(p["asset"] == "USD/2" for p in entry.formance_postings)


def test_the_default_is_still_gbp() -> None:
    entry = sales_invoice(_sale(), _codes())

    assert all(p["asset"] == "GBP/2" for p in entry.formance_postings)


def test_the_currency_changes_the_asset_only_never_an_amount() -> None:
    codes = _codes()
    gbp = sales_invoice(_sale(), codes)
    usd = sales_invoice(_sale(), codes, currency="USD")

    assert [p["amount"] for p in gbp.formance_postings] == [
        p["amount"] for p in usd.formance_postings
    ]
    assert [(leg.account, leg.debit_amount, leg.credit_amount) for leg in gbp.legs] == [
        (leg.account, leg.debit_amount, leg.credit_amount) for leg in usd.legs
    ]


def test_the_dispatcher_forwards_the_currency() -> None:
    entry = construct("sales-invoice", _sale(), _codes(), currency="EUR")

    assert all(p["asset"] == "EUR/2" for p in entry.formance_postings)


def test_the_dispatcher_default_is_gbp() -> None:
    entry = construct("sales-invoice", _sale(), _codes())

    assert all(p["asset"] == "GBP/2" for p in entry.formance_postings)


def test_an_unknown_skill_is_a_constructor_error() -> None:
    with pytest.raises(ConstructorError):
        construct("no-such-skill", _sale(), _codes())


def test_every_registered_constructor_accepts_a_currency() -> None:
    """Adding a skill without the kwarg would silently fall back to GBP."""
    for skill_id, constructor in CONSTRUCTORS.items():
        assert "currency" in constructor.__code__.co_varnames, skill_id
