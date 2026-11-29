"""F64-3 — the FX arithmetic (Contract F64-3 C1).

The rule: ``rate_e8`` is base minor units per document minor unit × 1e8;
``base = round_half_up(doc × rate_e8 / 1e8)``; a multi-leg journal allocates
the translated total with the largest-remainder rule so both sides balance to
the penny.
"""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from src.services import fx


# ---------------------------------------------------------------------------
# Rate parsing
# ---------------------------------------------------------------------------


def test_a_decimal_string_parses_exactly() -> None:
    assert fx.parse_rate_e8("0.85") == 85_000_000
    assert fx.parse_rate_e8("1.17234567") == 117_234_567
    assert fx.parse_rate_e8("1") == fx.RATE_SCALE
    assert fx.parse_rate_e8(" 1.5 ") == 150_000_000


def test_trailing_zeros_are_not_extra_precision() -> None:
    assert fx.parse_rate_e8("0.850000000") == 85_000_000


def test_absent_is_none() -> None:
    assert fx.parse_rate_e8(None) is None


@pytest.mark.parametrize(
    "raw",
    ["0", "0.0", "-0.85", "junk", "", "1.123456789", "NaN", "Infinity"],
)
def test_an_unusable_rate_is_refused_by_name(raw: str) -> None:
    with pytest.raises(fx.FxRateError) as raised:
        fx.parse_rate_e8(raw)
    assert raised.value.code == "fx_rate_invalid"


def test_format_round_trips() -> None:
    assert fx.format_rate_e8(85_000_000) == "0.85"
    assert fx.format_rate_e8(117_234_567) == "1.17234567"
    assert fx.format_rate_e8(fx.RATE_SCALE) == "1"
    assert fx.format_rate_e8(None) == "1"
    assert fx.parse_rate_e8(fx.format_rate_e8(117_234_567)) == 117_234_567


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------


def test_translation_rounds_half_up() -> None:
    assert fx.translate(1000, 85_000_000) == 850
    assert fx.translate(1001, 85_000_000) == 851  # 850.85
    assert fx.translate(3, 85_000_000) == 3  # 2.55 -> 3
    assert fx.translate(1, 85_000_000) == 1  # 0.85 -> 1
    assert fx.translate(-1, 85_000_000) == -1  # -0.85 -> -1 (away from zero)


def test_same_currency_is_untouched() -> None:
    assert fx.translate(12_345, None) == 12_345
    assert fx.translate(12_345, fx.RATE_SCALE) == 12_345


# ---------------------------------------------------------------------------
# Allocation — the journal must balance exactly
# ---------------------------------------------------------------------------


def test_the_residue_lands_on_the_largest_remainder() -> None:
    # 1000 -> 850.00, 2001 -> 1700.85, 600 -> 510.00; individual rounding
    # would give 850 + 1701 + 510 = 3061 — the same total here, but the
    # rule must still hand the residue to the 2001 line, not the first.
    amounts = [1000, 2001, 600]
    target = fx.translate(sum(amounts), 85_000_000)
    assert target == 3061
    assert fx.allocate(amounts, 85_000_000, target) == [850, 1701, 510]


def test_allocation_balances_when_rounding_disagrees() -> None:
    # 1 + 1 + 1 at 0.85: every leg rounds up to 1, yet the total rounds to 3.
    # The residue is handed out, never dropped.
    amounts = [1, 1, 1]
    target = fx.translate(sum(amounts), 85_000_000)
    parts = fx.allocate(amounts, 85_000_000, target)
    assert sum(parts) == target == 3
    assert parts == [1, 1, 1]


def test_both_sides_of_an_entry_balance_exactly() -> None:
    debits = [3_001, 7_777]
    credits = [5_000, 5_778]
    base_debits, base_credits = fx.translate_entry(
        debits, credits, 117_234_567
    )
    assert sum(base_debits) == sum(base_credits)
    assert sum(base_debits) == fx.translate(sum(debits), 117_234_567)


def test_an_unbalanced_document_entry_is_a_caller_bug() -> None:
    with pytest.raises(ValueError):
        fx.translate_entry([100], [99], 85_000_000)


# ---------------------------------------------------------------------------
# The invoice builder — base postings, exact balance (Contract F64-3 C1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_eur_invoice_posts_balanced_base_legs(monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.models.invoice import Invoice, InvoiceLine
    from src.services.coa_service import CoaService
    from src.services.invoice_service import InvoiceService
    from src.services.invoice_service import TAX_SYSTEM_VAT

    entity_id = uuid.uuid4()
    entity = SimpleNamespace(
        id=entity_id, name="Blue Harbour Ltd", currency="GBP",
        tax_system=TAX_SYSTEM_VAT,
    )

    vat_amount = 600
    lines = [
        InvoiceLine(
            description="Widgets",
            quantity=1,
            unit_price=1000,
            vat_rate="20%",
            vat_rate_bp=2000,
            vat_amount=200,
            line_total=1200,
            revenue_account_code="4000",
        ),
        InvoiceLine(
            description="Gadgets",
            quantity=1,
            unit_price=2001,
            vat_rate="20%",
            vat_rate_bp=2000,
            vat_amount=400,
            line_total=2401,
            revenue_account_code="4010",
        ),
    ]
    invoice = Invoice(
        id=uuid.uuid4(),
        entity_id=entity_id,
        reference="INV-EUR-1",
        status="draft",
        issue_date=date(2026, 11, 30),
        due_date=date(2026, 12, 30),
        subtotal=3001,
        vat_total=vat_amount,
        total=3601,
        currency="EUR",
        exchange_rate_e8=85_000_000,
        lines=lines,
    )

    accounts = {
        "1100": SimpleNamespace(id=uuid.uuid4(), code="1100", category="Asset"),
        "4000": SimpleNamespace(id=uuid.uuid4(), code="4000", category="Revenue"),
        "4010": SimpleNamespace(id=uuid.uuid4(), code="4010", category="Revenue"),
        "2210": SimpleNamespace(id=uuid.uuid4(), code="2210", category="Liability"),
    }

    async def fake_account(db, code, entity_id=None):
        return accounts[code]

    monkeypatch.setattr(CoaService, "get_account_by_code", fake_account)
    monkeypatch.setattr(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=entity_id)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value=TAX_SYSTEM_VAT)
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)

    postings = await InvoiceService.build_invoice_postings(db, invoice)

    debits = sum(p.debit_amount for p in postings)
    credits = sum(p.credit_amount for p in postings)
    assert debits == credits == 3061  # translate(3601, 0.85) = 3060.85 -> 3061

    ar = next(p for p in postings if p.debit_amount)
    assert ar.debit_amount == 3061
    by_account = {
        p.account_id: p.credit_amount for p in postings if p.credit_amount
    }
    # 850.00 + 1700.85 + 510.00 floors to 3060; the 0.85 remainder is on the
    # 4010 leg, so THAT line takes the extra penny and VAT keeps its own
    # base. One aggregated revenue leg would hide a slicing bug.
    assert by_account[accounts["4000"].id] == 850
    assert by_account[accounts["4010"].id] == 1701
    assert by_account[accounts["2210"].id] == 510

    # The document keeps its own numbers.
    assert invoice.total == 3601
    assert invoice.currency == "EUR"


@pytest.mark.asyncio
async def test_a_same_currency_invoice_builder_is_byte_for_byte(monkeypatch) -> None:
    from datetime import date
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from src.models.invoice import Invoice, InvoiceLine
    from src.services.coa_service import CoaService
    from src.services.invoice_service import InvoiceService
    from src.services.invoice_service import TAX_SYSTEM_VAT

    entity_id = uuid.uuid4()
    entity = SimpleNamespace(
        id=entity_id, name="Blue Harbour Ltd", currency="GBP",
        tax_system=TAX_SYSTEM_VAT,
    )
    invoice = Invoice(
        id=uuid.uuid4(),
        entity_id=entity_id,
        reference="INV-GBP-1",
        status="draft",
        issue_date=date(2026, 11, 30),
        due_date=date(2026, 12, 30),
        subtotal=3000,
        vat_total=600,
        total=3600,
        currency="GBP",
        exchange_rate_e8=None,
        lines=[
            InvoiceLine(
                description="Widgets",
                quantity=1,
                unit_price=3000,
                vat_rate="20%",
                vat_rate_bp=2000,
                vat_amount=600,
                line_total=3600,
                revenue_account_code="4000",
            )
        ],
    )
    accounts = {
        "1100": SimpleNamespace(id=uuid.uuid4(), code="1100", category="Asset"),
        "4000": SimpleNamespace(id=uuid.uuid4(), code="4000", category="Revenue"),
        "2210": SimpleNamespace(id=uuid.uuid4(), code="2210", category="Liability"),
    }

    async def fake_account(db, code, entity_id=None):
        return accounts[code]

    monkeypatch.setattr(CoaService, "get_account_by_code", fake_account)
    monkeypatch.setattr(
        InvoiceService, "_invoice_entity_scope", AsyncMock(return_value=entity_id)
    )
    monkeypatch.setattr(
        InvoiceService, "_entity_tax_system", AsyncMock(return_value=TAX_SYSTEM_VAT)
    )
    db = AsyncMock()
    db.get = AsyncMock(return_value=entity)

    postings = await InvoiceService.build_invoice_postings(db, invoice)

    assert sum(p.debit_amount for p in postings) == 3600
    assert sum(p.credit_amount for p in postings) == 3600
    assert sorted(
        (p.debit_amount, p.credit_amount) for p in postings
    ) == [(0, 600), (0, 3000), (3600, 0)]
