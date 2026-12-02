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
    outcome = await InvoiceService.approve_invoice(world.db, created.id, None)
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
            amount_document=120000,  # the invoice's whole €1,200.00
            amount_base=105000,  # £1,050.00 received against £1,020.00 AR
            bank_account_code="1010",
        ),
    )

    assert settlement.amount_document == 120000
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
            amount_document=120000,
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


async def test_two_partial_settlements_then_the_closing_one(world) -> None:
    """P3: the allocations sum to the journal's AR leg EXACTLY, and the
    status follows the cumulative document rather than the last receipt."""
    invoice = await _issued_foreign_invoice(world)

    first = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=5),
            amount_document=50000,
            amount_base=42500,  # 0.85 exactly
            bank_account_code="1010",
        ),
    )
    assert (first.amount_document, first.ar_base) == (50000, 42500)
    assert first.fx_difference == 0
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "partially_paid"
    assert stored.paid_at is None

    second = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=6),
            amount_document=40000,
            amount_base=34000,
            bank_account_code="1010",
        ),
    )
    assert second.ar_base == 34000
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "partially_paid"

    closing = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=7),
            amount_document=30000,
            amount_base=26000,
            bank_account_code="1010",
        ),
    )
    # 102000 − 42500 − 34000: the residue belongs to the closing receipt.
    assert closing.ar_base == 25500
    assert closing.fx_difference == 500
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "paid"
    assert stored.paid_at is not None

    rows = (
        await world.db.execute(
            select(InvoiceSettlement)
            .where(InvoiceSettlement.invoice_id == invoice.id)
            .order_by(InvoiceSettlement.settled_on)
        )
    ).scalars().all()
    assert [row.amount_document for row in rows] == [50000, 40000, 30000]
    assert sum(row.ar_base for row in rows) == 102000

    listing = await InvoiceService.list_settlements(world.db, invoice.id)
    assert listing.status == "paid"
    assert listing.amount_document_settled == 120000
    assert listing.amount_document_outstanding == 0
    assert listing.amount_base_settled == 102500
    assert [row.settled_on for row in listing.settlements] == [
        TODAY + timedelta(days=5),
        TODAY + timedelta(days=6),
        TODAY + timedelta(days=7),
    ]

    # The single-settlement read stays backwards compatible: it is the first
    # allocation in settlement-date order.
    first_read = await InvoiceService.get_settlement(world.db, invoice.id)
    assert first_read.id == first.id


async def test_the_closing_allocation_absorbs_the_rounding_residue(world) -> None:
    """At a rate that rounds, the closing share is the journal AR minus what
    the earlier shares took — never a fourth rounding."""
    invoice = await _issued_foreign_invoice(world, rate="0.855")
    # Journal AR = 120000 × 0.855 = 102600 exactly.
    for amount_document in (33333, 33333):
        share = await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY + timedelta(days=5),
                amount_document=amount_document,
                amount_base=28500,  # round(33333 × 0.855)
                bank_account_code="1010",
            ),
        )
        assert share.ar_base == 28500

    closing = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=6),
            amount_document=53334,
            amount_base=45600,
            bank_account_code="1010",
        ),
    )
    # 102600 − 28500 − 28500; round(53334 × 0.855) alone would be 45601.
    assert closing.ar_base == 45600
    assert closing.fx_difference == 0
    rows = (
        await world.db.execute(
            select(InvoiceSettlement).where(
                InvoiceSettlement.invoice_id == invoice.id
            )
        )
    ).scalars().all()
    assert sum(row.ar_base for row in rows) == 102600


async def test_settling_past_the_invoice_total_is_refused(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=5),
            amount_document=100000,
            amount_base=85000,
            bank_account_code="1010",
        ),
    )

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY + timedelta(days=6),
                amount_document=30000,
                amount_base=25500,
                bank_account_code="1010",
            ),
        )
    assert refused.value.status_code == 422
    assert refused.value.error_type == "invoice_over_settled"
    assert "20000" in refused.value.message


async def test_a_same_currency_invoice_settles_at_rate_one(world) -> None:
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
    await InvoiceService.approve_invoice(world.db, created.id, None)
    invoice = await world.db.get(Invoice, created.id)
    invoice.status = "sent"
    await world.db.commit()

    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY,
            amount_document=60000,
            amount_base=60000,
            bank_account_code="1010",
        ),
    )
    assert (settlement.ar_base, settlement.fx_difference) == (60000, 0)
    assert await _postings(world, settlement.transaction_id) == {
        "1010": 60000,
        "1100": -60000,
    }
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "partially_paid"

    # Same currency has no carrying difference, so cash MUST be the document
    # portion: a discount is a credit note, not an exchange loss.
    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY,
                amount_document=60000,
                amount_base=59000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "invoice_settlement_amount_mismatch"


async def test_the_cash_basis_view_recognises_the_document_and_the_gain(
    world,
) -> None:
    invoice = await _issued_foreign_invoice(world)
    settlement = await InvoiceService.settle_invoice(
        world.db,
        invoice.id,
        InvoiceSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_document=120000,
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
                amount_document=120000,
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
                amount_document=120000,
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
                amount_document=120000,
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
            settled_on=TODAY,
            amount_document=120000,
            amount_base=0,
            bank_account_code="1010",
        )


def test_the_settled_document_portion_must_be_positive() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        InvoiceSettle(
            settled_on=TODAY,
            amount_document=0,
            amount_base=1,
            bank_account_code="1010",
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
                amount_document=120000,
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
    await InvoiceService.approve_invoice(world.db, created.id, None)
    invoice = await world.db.get(Invoice, created.id)
    await InvoiceService.cancel_invoice(world.db, invoice.id)

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.settle_invoice(
            world.db,
            invoice.id,
            InvoiceSettle(
                settled_on=TODAY,
                amount_document=120000,
                amount_base=105000,
                bank_account_code="1010",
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
    key = uuid.uuid5(
        uuid.NAMESPACE_URL, f"invoice-settlement:{invoice.id}:0"
    )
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
                settled_on=TODAY,
                amount_document=120000,
                amount_base=105000,
                bank_account_code="1010",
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
                settled_on=TODAY,
                amount_document=120000,
                amount_base=105000,
                bank_account_code="1010",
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
            amount_document=120000,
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


# ---------------------------------------------------------------------------
# P3 — partial credit notes
# ---------------------------------------------------------------------------


def _credit_line(unit_price: int) -> InvoiceLineCreate:
    return InvoiceLineCreate(
        description="Partial refund",
        quantity=1,
        unit_price=unit_price,
        vat_rate="20%",
        revenue_account_code="4000",
    )


async def _credit_note_journal(world, invoice: Invoice) -> Transaction:
    return (
        await world.db.execute(
            select(Transaction).where(
                Transaction.description
                == f"Credit note for {invoice.reference}"
            )
        )
    ).scalars().one()


async def test_a_partial_credit_reverses_only_its_portion(world) -> None:
    """A €360.00 credit on a €1,200.00 invoice reverses 30% of each posting
    leg in base (£306.00), and leaves the invoice's status untouched."""
    invoice = await _issued_foreign_invoice(world)

    credit = await InvoiceService.create_credit_note(
        world.db, invoice.id, reason="partial refund", lines=[_credit_line(30000)]
    )

    assert credit.total == -36000
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "sent"

    journal = await _credit_note_journal(world, invoice)
    assert await _postings(world, journal.id) == {
        "1100": -30600,
        "4000": 25500,
        "2210": 5100,
    }


async def test_a_second_partial_credit_that_closes_cancels(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    await InvoiceService.create_credit_note(
        world.db, invoice.id, lines=[_credit_line(30000)]
    )
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "sent"

    await InvoiceService.create_credit_note(
        world.db, invoice.id, lines=[_credit_line(70000)]
    )
    stored = await world.db.get(Invoice, invoice.id)
    assert stored.status == "cancelled"


async def test_crediting_past_the_invoice_gross_is_refused(world) -> None:
    invoice = await _issued_foreign_invoice(world)
    await InvoiceService.create_credit_note(
        world.db, invoice.id, lines=[_credit_line(50000)]
    )  # €600.00 of the €1,200.00 gross

    with pytest.raises(InvoiceServiceError) as refused:
        await InvoiceService.create_credit_note(
            world.db, invoice.id, lines=[_credit_line(50834)]
        )  # €610.00 would pass the gross by €10.00
    assert refused.value.status_code == 422
    assert refused.value.error_type == "invoice_over_credited"
    assert "60000" in refused.value.message
