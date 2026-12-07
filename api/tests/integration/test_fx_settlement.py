"""F64-3b — settling a foreign invoice and the realised difference.

Contract `docs/loop/f64/CONTRACT-F64-3b.md`. Runs the real InvoiceService,
TransactionService and CashBasisService against the F57 SQLite world.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from src.models.account import Account
from src.models.invoice import Invoice, InvoiceSettlement
from src.models.transaction import Posting, Transaction
from src.services.cash_basis import CashBasisService
from src.services.invoice_service import InvoiceService, InvoiceServiceError
from src.validators.invoice import (
    InvoiceCreate,
    InvoiceLineCreate,
    InvoiceSettle,
)
from tests.integration.test_f57_chat_sale_invoice import (
    NOW,
    TODAY,
    _make_world,
)


@pytest.fixture
async def world():
    w = await _make_world()
    # The F57 world has AR/revenue/VAT only; a settlement needs a bank and
    # the two realised-FX accounts the shipped templates now carry.
    for code, name, category, type_ in (
        ("1010", "Bank Current Account", "Asset", "Bank"),
        ("4900", "Exchange Gain (realised)", "Revenue", "Revenue"),
        ("5900", "Exchange Loss (realised)", "Expense", "Expense"),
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


async def _issued_foreign_invoice(world, *, rate: str = "0.85") -> Invoice:
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            currency="EUR",
            exchange_rate=rate,
            lines=[_line()],
        ),
    )
    outcome = await InvoiceService.approve_invoice(world.db, created.id, None, system_reason="test")
    assert outcome["status"] == "posted"
    invoice = await world.db.get(Invoice, created.id)
    # Issued, without rendering a PDF (WeasyPrint cannot run here).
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
        a.id: a.code
        for a in (
            await world.db.execute(select(Account))
        ).scalars().all()
    }
    signed: dict[str, int] = {}
    for row in rows:
        code = accounts[row.account_id]
        signed[code] = (
            signed.get(code, 0) + row.debit_amount - row.credit_amount
        )
    return signed


async def test_a_gain_settlement_posts_bank_ar_and_exchange_gain(world) -> None:
    invoice = await _issued_foreign_invoice(world)

    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=105000,  # £1,050.00 received against £1,020.00 AR
            bank_account_code="1010",
        ),
    )

    assert settlement.amount_base == 105000
    assert settlement.ar_base == 102000  # €1,200.00 × 0.85
    assert settlement.fx_difference == 3000

    assert await _postings(world, settlement.transaction_id) == {
        "1010": 105000,
        "1100": -102000,
        "4900": -3000,
    }

    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "paid"
    assert stored.paid_at is not None
    assert (stored.subtotal, stored.vat_total, stored.total) == (
        100000, 20000, 120000
    )

    row = (
        await world.db.execute(
            select(InvoiceSettlement).where(
                InvoiceSettlement.invoice_id == invoice.id
            )
        )
    ).scalar_one()
    assert row.fx_difference == 3000


async def test_a_loss_settlement_debits_exchange_loss(world) -> None:
    invoice = await _issued_foreign_invoice(world)

    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=99000,
            bank_account_code="1010",
        ),
    )

    assert settlement.fx_difference == -3000
    assert await _postings(world, settlement.transaction_id) == {
        "1010": 99000,
        "1100": -102000,
        "5900": 3000,
    }


async def test_settling_twice_is_refused(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    data = InvoiceSettle(
        settled_on=TODAY + timedelta(days=10),
        amount_base=105000,
        bank_account_code="1010",
    )
    await InvoiceService.settle_invoice(world.db, invoice.id, data)

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(world.db, invoice.id, data)
    assert refused.value.status_code == 409
    assert refused.value.error_type == "invoice_already_settled"


async def test_a_same_currency_invoice_has_no_settlement(world) -> None:
    created = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            lines=[_line()],
        ),
    )
    await InvoiceService.approve_invoice(world.db, created.id, None, system_reason="test")
    invoice = await world.db.get(Invoice, created.id)
    invoice.status = "sent"
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY,
                amount_base=120000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "fx_settlement_requires_foreign"


async def test_the_cash_basis_view_recognises_the_document_and_the_gain(
    world,
) -> None:
    invoice = await _issued_foreign_invoice(world)
    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=105000,
            bank_account_code="1010",
        ),
    )

    entity = world.entity
    result = await CashBasisService.recognise(
        world.db, entity, TODAY + timedelta(days=30)
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    revenue = sum(
        r.amount for r in result.recognitions if r.account.category == "Revenue"
    )
    assert revenue == 88000  # 85,000 net + 3,000 realised gain
    fx = [r for r in result.recognitions if r.source == "fx_realised"]
    assert [(r.account.code, r.amount) for r in fx] == [("4900", 3000)]
    assert all(r.date == settlement.settled_on for r in fx)


async def test_a_missing_exchange_account_is_refused_by_name(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    gain = (
        await world.db.execute(select(Account).where(Account.code == "4900"))
    ).scalar_one()
    await world.db.delete(gain)
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY + timedelta(days=10),
                amount_base=105000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "invoice_fx_account_missing"
    assert "4900" in refused.value.message


async def test_an_unknown_bank_account_is_refused_by_name(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY,
                amount_base=105000,
                bank_account_code="9999",
            ),
        )
    assert refused.value.error_type == "invoice_bank_account_missing"


async def test_an_unissued_invoice_cannot_be_settled(world) -> None:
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
    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            created.id,
            InvoiceSettle(
                settled_on=TODAY,
                amount_base=105000,
                bank_account_code="1010",
            ),
        )
    # The contract checks the journal before the lifecycle: a draft with
    # no journal is "not approved", not "not issued".
    assert refused.value.error_type == "invoice_not_approved"


def test_the_settlement_amount_must_be_positive() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        InvoiceSettle(
            settled_on=TODAY, amount_base=0, bank_account_code="1010"
        )


async def test_a_credited_invoice_cannot_be_settled(world) -> None:
    """A credit note already reversed the receivable; settling would clear
    the same AR twice. (The public credit-note flow cancels the invoice, but
    the guard also holds for a row written outside it.)"""
    from src.models.invoice import CreditNote

    invoice = await _issued_foreign_invoice(world)
    world.db.add(
        CreditNote(
            id=uuid.uuid4(),
            invoice_id=invoice.id,
            contact_id=world.customer.id,
            total=-120000,
        )
    )
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY + timedelta(days=10),
                amount_base=105000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "invoice_credited"


async def test_a_cancelled_invoice_cannot_be_settled(world) -> None:
    from src.models.invoice import Invoice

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
    await InvoiceService.approve_invoice(world.db, created.id, None, system_reason="test")
    invoice = await world.db.get(Invoice, created.id)
    await InvoiceService.cancel_invoice(world.db, invoice.id)

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY, amount_base=105000, bank_account_code="1010"
            ),
        )
    assert refused.value.error_type == "invoice_cancelled"


async def test_a_crashed_attempt_with_a_different_amount_is_a_named_conflict(
    world,
) -> None:
    """A receipt already posted for this invoice must not be re-labelled with
    a different cash amount by a retry (F64-3b verifier finding 1)."""
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    invoice = await _issued_foreign_invoice(world)
    ar = (
        await world.db.execute(select(Account).where(Account.code == "1100"))
    ).scalar_one()
    bank = (
        await world.db.execute(select(Account).where(Account.code == "1010"))
    ).scalar_one()
    key = uuid.uuid5(uuid.NAMESPACE_URL, f"invoice-settlement:{invoice.id}")
    await TransactionService.create_transaction(
        world.db,
        TransactionCreate(
            description="crashed first attempt",
            contact_id=world.customer.id,
            currency="GBP",
            effective_date=TODAY,
            idempotency_key=key,
            postings=[
                PostingCreate(account_id=bank.id, debit_amount=102000),
                PostingCreate(account_id=ar.id, credit_amount=102000),
            ],
        ),
        entity_id=world.entity.id,
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY, amount_base=105000, bank_account_code="1010"
            ),
        )
    assert refused.value.status_code == 409
    assert refused.value.error_type == "invoice_settlement_conflict"


async def test_a_gain_account_of_the_wrong_type_is_refused(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    gain = (
        await world.db.execute(select(Account).where(Account.code == "4900"))
    ).scalar_one()
    gain.category = "Expense"
    gain.type = "Expense"
    await world.db.commit()

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY, amount_base=105000, bank_account_code="1010"
            ),
        )
    assert refused.value.error_type == "invoice_fx_account_missing"
    assert "Revenue/Revenue" in refused.value.message


async def test_a_legacy_null_entity_invoice_still_pins_its_receipt(world) -> None:
    """A pre-034 invoice (entity NULL) settles under the single active entity;
    its journal is entity-scoped, so the cash-basis pin must still find the
    document instead of booking the receipt as unapplied income."""
    invoice = await _issued_foreign_invoice(world)
    invoice.entity_id = None
    await world.db.commit()

    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=105000,
            bank_account_code="1010",
        ),
    )
    result = await CashBasisService.recognise(
        world.db, world.entity, TODAY + timedelta(days=30)
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    assert result.documents[0].outstanding == 0
    revenue = sum(
        r.amount for r in result.recognitions if r.account.category == "Revenue"
    )
    assert revenue == 88000
    assert settlement.ar_base == 102000
