"""F64-3b — every shipped chart carries the realised-FX pair.

A new entity must be able to settle a foreign invoice without an account-
creation detour: 4900 Exchange Gain (Revenue) and 5900 Exchange Loss
(Expense). Existing entities are refused by name until they add them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

TEMPLATES = sorted(
    (Path(__file__).resolve().parents[2] / "src" / "coa_templates").glob("*.json")
)


def _accounts(path: Path) -> dict[str, dict]:
    data = json.loads(path.read_text())
    return {account["code"]: account for account in data}


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.stem)
def test_every_template_has_the_realised_fx_pair(path: Path) -> None:
    accounts = _accounts(path)
    gain = accounts["4900"]
    loss = accounts["5900"]
    assert gain["category"] == "Revenue" and gain["type"] == "Revenue"
    assert loss["category"] == "Expense" and loss["type"] == "Expense"
    # No VAT: an exchange difference is not a taxable supply.
    assert gain.get("vat_rate") is None
    assert loss.get("vat_rate") is None


@pytest.mark.parametrize("path", TEMPLATES, ids=lambda p: p.stem)
def test_every_template_has_the_unrealised_fx_pair(path: Path) -> None:
    accounts = _accounts(path)
    gain = accounts["4910"]
    loss = accounts["5910"]
    assert gain["category"] == "Revenue" and gain["type"] == "Revenue"
    assert loss["category"] == "Expense" and loss["type"] == "Expense"
    assert gain.get("vat_rate") is None
    assert loss.get("vat_rate") is None
