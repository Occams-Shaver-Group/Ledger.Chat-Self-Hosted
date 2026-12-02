"""F64-3c — period-end revaluation of foreign receivables (SQLite world)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from src.models.account import Account
from src.models.fx_revaluation import FxRevaluation
from src.models.invoice import Invoice
from src.models.transaction import Posting
from src.services.cash_basis import CashBasisService
from src.services.fx_revaluation import FxRevaluationError, FxRevaluationService
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.validators.invoice import (
    InvoiceCreate,
    InvoiceLineCreate,
    InvoiceSettle,
)
from tests.integration.test_f57_chat_sale_invoice import NOW, TODAY, _make_world


@pytest.fixture
async def world():
    w = await _make_world()
    for code, name, category, type_ in (
        ("1010", "Bank Current Account", "Asset", "Bank"),
        ("4900", "Exchange Gain (realised)", "Revenue", "Revenue"),
        ("5900", "Exchange Loss (realised)", "Expense", "Expense"),
        ("4910", "Exchange Gain (unrealised)", "Revenue", "Revenue"),
        ("5910", "Exchange Loss (unrealised)", "Expense", "Expense"),
    ):
        w.db.add(
            Account(
                id=uuid.uuid4(),
                entity_id=w.entity.id,
                code=code,
                name=name,
                category=category,
                type=type_,
                is_active=True,
            )
        )
    await w.db.commit()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


def _line() -> InvoiceLineCreate:
    return InvoiceLineCreate(
        description="Consulting",
        quantity=1,
        unit_price=100000,
        vat_rate="20%",
        revenue_account_code="4000",
    )


async def _issued_invoice(world) -> Invoice:
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            currency="EUR",
            exchange_rate="0.85",
            lines=[_line()],
        ),
    )
    outcome = await InvoiceService.approve_invoice(world.db, created.id, None)
    assert outcome["status"] == "posted"
    invoice = await world.db.get(Invoice, created.id)
    invoice.status = "sent"
    await world.db.commit()
    return invoice


async def _postings(world, transaction_id: uuid.UUID) -> dict[str, int]:
    rows = (
        await world.db.execute(
            select(Posting).where(Posting.transaction_id == transaction_id)
        )
    ).scalars().all()
    accounts = {
        a.id: a.code for a in (await world.db.execute(select(Account))).scalars().all()
    }
    signed: dict[str, int] = {}
    for row in rows:
        code = accounts[row.account_id]
        signed[code] = signed.get(code, 0) + row.debit_amount - row.credit_amount
    return signed


async def test_a_gain_revaluation_posts_the_pair_and_keeps_the_document(world) -> None:
    invoice = await _issued_invoice(world)

    result = await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )

    assert len(result.created) == 1
    line = result.created[0]
    assert (line.carrying_base, line.revalued_base, line.fx_difference) == (
        102000,
        108000,
        6000,
    )
    assert result.totals == {"EUR": 6000}

    assert await _postings(world, line.revaluation_transaction_id) == {
        "1100": 6000,
        "4910": -6000,
    }
    assert await _postings(world, line.reversal_transaction_id) == {
        "1100": -6000,
        "4910": 6000,
    }

    stored = await world.db.get(Invoice, invoice.id)
    assert (stored.subtotal, stored.vat_total, stored.total) == (
        100000,
        20000,
        120000,
    )
    assert stored.currency == "EUR"


async def test_a_loss_revaluation_debits_the_unrealised_loss(world) -> None:
    await _issued_invoice(world)

    result = await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.80"},
        entity_id=world.entity.id,
    )

    line = result.created[0]
    assert line.fx_difference == -6000
    assert await _postings(world, line.revaluation_transaction_id) == {
        "1100": -6000,
        "5910": 6000,
    }


async def test_a_zero_difference_posts_nothing_and_a_rerun_creates_nothing(
    world,
) -> None:
    invoice = await _issued_invoice(world)

    zero = await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.85"},
        entity_id=world.entity.id,
    )
    assert zero.created == []
    assert zero.skipped == [invoice.id]

    first = await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )
    assert len(first.created) == 1

    again = await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.95"},
        entity_id=world.entity.id,
    )
    assert again.created == []
    assert again.skipped == [invoice.id]

    rows = (
        await world.db.execute(
            select(FxRevaluation).where(FxRevaluation.invoice_id == invoice.id)
        )
    ).scalars().all()
    assert len(rows) == 1


async def test_a_missing_unrealised_gain_account_is_refused_by_name(world) -> None:
    await _issued_invoice(world)
    gain = (
        await world.db.execute(select(Account).where(Account.code == "4910"))
    ).scalar_one()
    await world.db.delete(gain)
    await world.db.commit()

    with pytest.raises(FxRevaluationError) as refused:
        await FxRevaluationService.run(
            world.db,
            period_end=TODAY,
            rates={"EUR": "0.90"},
            entity_id=world.entity.id,
        )
    assert refused.value.error_type == "fx_revaluation_account_missing"
    assert "4910" in refused.value.message


async def test_a_settled_invoice_is_not_revalued(world) -> None:
    invoice = await _issued_invoice(world)
    await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY,
            amount_document=120000,
            amount_base=105000,
            bank_account_code="1010"
        ),
    )

    result = await FxRevaluationService.run(
        world.db,
        period_end=TODAY + timedelta(days=10),
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )
    # A settled invoice is not an OPEN item: it is not a candidate at all.
    assert result.created == []
    assert result.skipped == []


async def test_settling_on_the_revaluation_date_is_refused(world) -> None:
    invoice = await _issued_invoice(world)
    await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY,
                amount_document=120000,
                amount_base=108000,
                bank_account_code="1010"
            ),
        )
    assert refused.value.status_code == 409
    assert refused.value.error_type == "fx_settlement_after_revaluation"

    # The day the reversal lands is fine; the settlement realises against the
    # original carrying amount (102,000), not the revalued one.
    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=1),
            amount_document=120000,
            amount_base=105000,
            bank_account_code="1010",
        ),
    )
    assert settlement.ar_base == 102000
    assert settlement.fx_difference == 3000


async def test_the_cash_basis_view_ignores_the_unrealised_pair(world) -> None:
    await _issued_invoice(world)
    await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )

    result = await CashBasisService.recognise(
        world.db, world.entity, TODAY + timedelta(days=30)
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    # Nothing was received, so there is nothing to recognise — and the
    # revaluation is not cash income.
    assert result.recognitions == []
    assert result.fx_excluded == []


async def test_an_invoice_issued_after_the_period_end_is_not_revalued(world) -> None:
    """A January close must not revalue a February invoice (verifier #3)."""
    future = TODAY + timedelta(days=5)
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=future,
            due_date=future + timedelta(days=30),
            currency="EUR",
            exchange_rate="0.85",
            lines=[_line()],
        ),
    )
    await InvoiceService.approve_invoice(world.db, created.id, None)
    invoice = await world.db.get(Invoice, created.id)
    invoice.status = "sent"
    await world.db.commit()

    result = await FxRevaluationService.run(
        world.db,
        period_end=TODAY,
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )
    assert result.created == []
    assert result.skipped == []

    later = await FxRevaluationService.run(
        world.db,
        period_end=future,
        rates={"EUR": "0.90"},
        entity_id=world.entity.id,
    )
    assert len(later.created) == 1
    assert later.created[0].invoice_id == invoice.id
