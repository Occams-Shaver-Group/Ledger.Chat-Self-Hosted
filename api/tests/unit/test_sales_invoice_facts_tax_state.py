"""F63-4c — the sales-invoice facts carry an optional US state.

The assistant can name the state the sale is taxed in, but only the LINE
schema normalises it; these facts pass it through untouched. A payload that
spells the state wrong is rejected by ``parse_facts`` (as a
``ConstructorError``, never pydantic's exception) instead of reaching the
resolver as a lookup that cannot match.
"""

from __future__ import annotations

import pytest

from src.constructors import ConstructorError
from src.constructors.facts import (
    SalesInvoiceFacts,
    SalesInvoiceLinesFacts,
    parse_facts,
)

BASE = {
    "customer_name": "Acme Corp",
    "invoice_date": "2026-11-29",
    "description": "Consulting",
    "net_pence": 10000,
    "vat_rate": "20%",
    "revenue_account_code": "4000",
}


def test_the_single_line_shape_accepts_a_state() -> None:
    facts = parse_facts("sales-invoice", {**BASE, "tax_state": "CA"})
    assert isinstance(facts, SalesInvoiceFacts)
    assert facts.tax_state == "CA"


def test_the_state_is_absent_when_not_sent() -> None:
    facts = parse_facts("sales-invoice", dict(BASE))
    assert facts.tax_state is None


def test_a_three_letter_code_is_rejected() -> None:
    with pytest.raises(ConstructorError) as exc_info:
        parse_facts("sales-invoice", {**BASE, "tax_state": "CAL"})
    assert "tax_state" in str(exc_info.value)


def test_the_legacy_multi_line_shape_carries_it_on_the_line() -> None:
    facts = parse_facts(
        "sales-invoice",
        {
            "customer_name": "Acme Corp",
            "invoice_date": "2026-11-29",
            "lines": [
                {
                    "description": "Consulting",
                    "net_pence": 10000,
                    "vat_rate": "20%",
                    "revenue_account_code": "4000",
                    "tax_state": "OH",
                }
            ],
        },
    )
    assert isinstance(facts, SalesInvoiceLinesFacts)
    assert facts.lines[0].tax_state == "OH"
