"""F63-4 D — the liability account is the ENTITY's, not a literal.

The defect: ``build_invoice_postings`` hard-coded Output VAT to ``2210``. The
US charts have ``2200 Sales Tax Payable`` and no 2210 as a VAT account, so a
US invoice failed with "COA is missing 2210" — loud, but the code had no
concept of where a US entity's tax liability lives.

One resolver (``tax_rate_service.tax_liability_code``) and one builder: a GB
invoice posts to 2210, a US one to 2200, and a missing account is still a 422
naming the code.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services import coa_service
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.services.tax_rate_service import (
    input_tax_code,
    tax_liability_code,
)

ENTITY_ID = uuid.uuid4()


def test_the_resolver_table() -> None:
    assert tax_liability_code("vat") == "2210"
    assert tax_liability_code("sales_tax") == "2200"
    assert tax_liability_code("none") is None
    assert input_tax_code("vat") == "2220"
    assert input_tax_code("sales_tax") is None
    assert input_tax_code("none") is None


def _invoice(vat_total: int = 20000, *, bp: int = 2000) -> SimpleNamespace:
    net = 100000
    line = SimpleNamespace(
        description="Consulting",
        unit_price=net,
        quantity=1,
        revenue_account_code="4000",
        vat_rate="20%" if bp == 2000 else "0%",
        vat_rate_bp=bp,
        vat_amount=net * bp // 10000,
        reverse_charge=False,
    )
    return SimpleNamespace(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        subtotal=net,
        vat_total=vat_total,
        total=net + vat_total,
        lines=[line],
    )


def _entity(tax_system: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=ENTITY_ID,
        tax_system=tax_system,
        jurisdiction="US" if tax_system == "sales_tax" else "GB",
    )


@pytest.fixture
def posted(monkeypatch) -> dict:
    """Wire the builder to a fake entity and a recording chart of accounts."""
    captured: dict = {"codes": [], "entity": None}
    accounts = {
        code: SimpleNamespace(id=uuid.uuid4(), code=code, category=category)
        for code, category in (
            ("1100", "Asset"),
            ("4000", "Revenue"),
            ("2210", "Liability"),
            ("2200", "Liability"),
        )
    }
    captured["accounts"] = accounts

    async def fake_get_account(db, code, *, entity_id=None):
        captured["codes"].append(code)
        if code in captured.get("missing", ()):
            return None
        return accounts.get(code)

    monkeypatch.setattr(
        coa_service.CoaService, "get_account_by_code", fake_get_account
    )
    return captured


def _db(monkeypatch, tax_system: str) -> AsyncMock:
    entity = _entity(tax_system)
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)
    monkeypatch.setattr(
        InvoiceService,
        "_invoice_entity_scope",
        AsyncMock(return_value=ENTITY_ID),
    )
    return db


# ---------------------------------------------------------------------------
# GB → 2210, US → 2200
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_gb_entity_posts_output_vat_to_2210(
    posted, monkeypatch
) -> None:
    db = _db(monkeypatch, "vat")
    postings = await InvoiceService.build_invoice_postings(db, _invoice())

    assert "2210" in posted["codes"]
    vat_leg = [
        p for p in postings if p.account_id == posted["accounts"]["2210"].id
    ]
    assert len(vat_leg) == 1
    assert vat_leg[0].credit_amount == 20000
    assert "Output VAT" in vat_leg[0].description


@pytest.mark.asyncio
async def test_a_us_entity_posts_sales_tax_to_2200(
    posted, monkeypatch
) -> None:
    db = _db(monkeypatch, "sales_tax")
    postings = await InvoiceService.build_invoice_postings(db, _invoice())

    assert "2200" in posted["codes"]
    assert "2210" not in posted["codes"]
    tax_leg = [
        p for p in postings if p.account_id == posted["accounts"]["2200"].id
    ]
    assert len(tax_leg) == 1
    assert tax_leg[0].credit_amount == 20000
    assert "Sales tax" in tax_leg[0].description


# ---------------------------------------------------------------------------
# A missing account is a 422 naming the code
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_chart_missing_2200_is_a_422_naming_2200(
    posted, monkeypatch
) -> None:
    posted["missing"] = ("2200",)
    db = _db(monkeypatch, "sales_tax")

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.build_invoice_postings(db, _invoice())

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invoice_account_missing"
    assert "2200" in exc_info.value.message


@pytest.mark.asyncio
async def test_a_chart_missing_2210_is_a_422_naming_2210(
    posted, monkeypatch
) -> None:
    posted["missing"] = ("2210",)
    db = _db(monkeypatch, "vat")

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.build_invoice_postings(db, _invoice())
    assert "2210" in exc_info.value.message


# ---------------------------------------------------------------------------
# 'none' + tax cannot post, and nothing is resolved first
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_none_entity_with_tax_refuses_before_posting(
    posted, monkeypatch
) -> None:
    db = _db(monkeypatch, "none")

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.build_invoice_postings(db, _invoice(vat_total=2000))

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invoice_tax_system_conflict"
    assert "none" in exc_info.value.message
    assert posted["codes"] == []  # no account was even looked up


@pytest.mark.asyncio
async def test_a_none_entity_without_tax_posts_nothing_to_a_tax_account(
    posted, monkeypatch
) -> None:
    db = _db(monkeypatch, "none")
    postings = await InvoiceService.build_invoice_postings(
        db, _invoice(vat_total=0, bp=0)
    )
    assert "2210" not in posted["codes"]
    assert "2200" not in posted["codes"]
    assert all(p.credit_amount != 0 or p.debit_amount != 0 for p in postings)


# ---------------------------------------------------------------------------
# F63-4 corrections — vat_rate_bp has a consumer that refuses an edit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_legacy_rounded_line_one_penny_high_still_posts(
    posted, monkeypatch
) -> None:
    """A row written under the old ``round()`` is not an edit.

    ``_calculate_vat`` rounded until 0258ecd and the recurring path rounded
    until F63-4, so a stored vat_amount may be floor(net × bp) + 1. That row
    must preview, approve and cancel.
    """
    db = _db(monkeypatch, "vat")
    invoice = _invoice()
    invoice.lines[0].vat_amount = 20001  # floor is 20000; rounder's penny

    postings = await InvoiceService.build_invoice_postings(db, invoice)
    assert sum(p.debit_amount for p in postings) == sum(
        p.credit_amount for p in postings
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_vat", [20002, 19999])
async def test_a_line_two_pence_high_or_below_the_floor_is_refused(
    posted, monkeypatch, stored_vat: int
) -> None:
    """The band is [floor, floor + 1]; anything else is still a 422."""
    db = _db(monkeypatch, "vat")
    invoice = _invoice()
    invoice.lines[0].vat_amount = stored_vat

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.build_invoice_postings(db, invoice)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invoice_line_tax_inconsistent"


@pytest.mark.asyncio
async def test_a_hand_edited_line_is_refused_by_name(posted, monkeypatch) -> None:
    """A stored tax that its own basis points do not support cannot post."""
    db = _db(monkeypatch, "vat")
    invoice = _invoice()
    invoice.lines[0].vat_amount = 10000  # hand-edited: half the tax the rate says

    with pytest.raises(InvoiceServiceError) as exc_info:
        await InvoiceService.build_invoice_postings(db, invoice)

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_type == "invoice_line_tax_inconsistent"
    assert "Consulting" in exc_info.value.message
    assert "10000" in exc_info.value.message
    assert "20000" in exc_info.value.message
    assert posted["codes"] == []  # refused before any account lookup


@pytest.mark.asyncio
async def test_a_consistent_line_still_posts(posted, monkeypatch) -> None:
    """The normal row — the check must not refuse what the service wrote."""
    db = _db(monkeypatch, "vat")
    postings = await InvoiceService.build_invoice_postings(db, _invoice())
    assert sum(p.debit_amount for p in postings) == sum(
        p.credit_amount for p in postings
    )


def test_the_backfilled_legacy_rates_satisfy_the_check_exactly() -> None:
    """038 backfills 20%/5%/0%/exempt; those rows must pass, not be refused.

    ``net//5 == net*2000//10000`` and ``net//20 == net*500//10000`` hold for
    every integer net, which is why the migration's labels are safe under the
    new consumer.
    """
    from src.services.vat_math import vat_from_net_bp

    for net in (1, 99, 100, 333, 9999, 10000, 1234567):
        assert vat_from_net_bp(net, 2000) == net // 5
        assert vat_from_net_bp(net, 500) == net // 20
        assert vat_from_net_bp(net, 0) == 0
