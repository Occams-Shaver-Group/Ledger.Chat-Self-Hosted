"""F64-3c-2 — period-end revaluation of foreign supplier bills (AP).

Contract `docs/loop/f64/CONTRACT-F64-3c-2.md`. Runs the real
BillFxRevaluationService, BillSettlementService and CashBasisService against
the F57 SQLite world.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from src.models.account import Account
from src.models.bill_fx_revaluation import BillFxRevaluation
from src.models.transaction import Transaction
from src.services.bill_fx_revaluation import (
    BillFxRevaluationError,
    BillFxRevaluationService,
)
from src.services.bill_settlement import BillSettlementService
from src.services.cash_basis import CashBasisService
from src.services.transaction_service import TransactionService
from src.validators.transaction import (
    BillSettle,
    PostingCreate,
    TransactionCreate,
)
from tests.integration.test_f57_chat_sale_invoice import NOW, TODAY, _make_world
from tests.integration.test_fx_bill_settlement import (
    _account,
    _posted_bill,
    _postings,
)

PERIOD_END = TODAY + timedelta(days=20)


@pytest.fixture
async def world():
    w = await _make_world()
    for code, name, category, type_ in (
        ("1010", "Bank Current Account", "Asset", "Bank"),
        ("2000", "Accounts Payable", "Liability", "CurrentLiability"),
        ("5000", "Office Costs", "Expense", "Expense"),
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
    from src.models.contact import Contact

    w.supplier = Contact(
        id=uuid.uuid4(),
        entity_id=w.entity.id,
        type="supplier",
        name="Nordlicht GmbH",
        company=None,
        email=None,
        phone=None,
        address_line1="1 Hafenstrasse",
        address_line2=None,
        city="Hamburg",
        postcode="20095",
        country="DE",
        vat_number=None,
        payment_terms="Net 30",
        default_gl_account_id=None,
        currency="EUR",
        status="active",
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )
    w.db.add(w.supplier)
    await w.db.commit()
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


async def _run(world, rate: str = "0.90"):
    return await BillFxRevaluationService.run(
        world.db,
        period_end=PERIOD_END,
        rates={"EUR": rate},
        entity_id=world.entity.id,
    )


async def test_a_payable_rising_posts_an_unrealised_loss(world) -> None:
    bill = await _posted_bill(world)

    result = await _run(world, "0.90")

    assert len(result.created) == 1
    line = result.created[0]
    assert (line.carrying_base, line.revalued_base, line.fx_difference) == (
        85000,
        90000,
        5000,
    )
    assert await _postings(world, line.revaluation_transaction_id) == {
        "2000": -5000,  # AP credit increases the payable
        "5910": 5000,
    }
    assert await _postings(world, line.reversal_transaction_id) == {
        "2000": 5000,
        "5910": -5000,
    }
    revaluation = (
        await world.db.execute(
            select(BillFxRevaluation).where(
                BillFxRevaluation.bill_transaction_id == bill.id
            )
        )
    ).scalar_one()
    assert revaluation.period_end == PERIOD_END
    assert revaluation.currency == "EUR"
    assert revaluation.closing_rate_e8 == 90000000


async def test_a_payable_falling_posts_an_unrealised_gain(world) -> None:
    await _posted_bill(world)

    result = await _run(world, "0.80")

    line = result.created[0]
    assert line.fx_difference == -5000
    assert await _postings(world, line.revaluation_transaction_id) == {
        "2000": 5000,
        "4910": -5000,
    }


async def test_the_pair_nets_to_zero_on_ap(world) -> None:
    bill = await _posted_bill(world)
    await _run(world, "0.90")

    ap = await _account(world, "2000")
    rows = (
        await world.db.execute(
            select(Transaction).where(
                Transaction.idempotency_key.in_(
                    [
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"fx-bill-revaluation:{bill.id}:"
                            f"{PERIOD_END.isoformat()}:revaluation",
                        ),
                        uuid.uuid5(
                            uuid.NAMESPACE_URL,
                            f"fx-bill-revaluation:{bill.id}:"
                            f"{PERIOD_END.isoformat()}:reversal",
                        ),
                    ]
                )
            )
        )
    ).scalars().all()
    from src.models.transaction import Posting

    net = 0
    for txn in rows:
        postings = (
            await world.db.execute(
                select(Posting).where(Posting.transaction_id == txn.id)
            )
        ).scalars().all()
        for posting in postings:
            if posting.account_id == ap.id:
                net += posting.credit_amount - posting.debit_amount
    assert net == 0


async def test_a_zero_difference_posts_nothing(world) -> None:
    await _posted_bill(world)

    result = await _run(world, "0.85")

    assert result.created == []
    assert result.skipped != []
    assert (
        await world.db.execute(select(BillFxRevaluation))
    ).scalars().all() == []


async def test_a_rerun_creates_nothing(world) -> None:
    await _posted_bill(world)
    await _run(world, "0.90")

    second = await _run(world, "0.90")

    assert second.created == []
    assert len(second.skipped) == 1


async def test_a_settled_bill_is_not_revalued(world) -> None:
    bill = await _posted_bill(world)
    await BillSettlementService.settle_bill(
        world.db,
        bill.id,
        BillSettle(
            settled_on=TODAY + timedelta(days=5),
            amount_base=82000,
            bank_account_code="1010",
        ),
    )

    result = await _run(world, "0.90")

    assert result.created == []
    assert bill.id in result.skipped


async def test_a_partially_paid_bill_is_not_revalued(world) -> None:
    bill = await _posted_bill(world)
    ap = await _account(world, "2000")
    bank = await _account(world, "1010")
    payment = await TransactionService.create_transaction(
        world.db,
        TransactionCreate(
            description="Part payment",
            contact_id=world.supplier.id,
            currency="GBP",
            effective_date=TODAY + timedelta(days=5),
            postings=[
                PostingCreate(account_id=ap.id, debit_amount=40000),
                PostingCreate(account_id=bank.id, credit_amount=40000),
            ],
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=world.entity.id,
        document_total=40000,
    )
    await TransactionService.post_transaction(
        world.db, payment.id, entity_id=world.entity.id
    )

    result = await _run(world, "0.90")

    assert result.created == []
    assert bill.id in result.skipped


async def test_draft_reversed_and_same_currency_bills_are_excluded(
    world,
) -> None:
    draft = await _posted_bill(world, post=False)
    reversed_bill = await _posted_bill(world)
    reversed_bill.status = "reversed"
    same_currency = await _posted_bill(world, currency="GBP", rate_e8=None)
    await world.db.commit()

    result = await _run(world, "0.90")

    # None of them is even a candidate: the run selects posted foreign bills.
    assert result.created == []
    assert result.skipped == []


async def test_a_missing_unrealised_account_is_refused_by_name(world) -> None:
    await _posted_bill(world)
    gain = await _account(world, "4910")
    await world.db.delete(gain)
    await world.db.commit()

    with pytest.raises(BillFxRevaluationError) as refused:
        await _run(world, "0.80")
    assert refused.value.error_type == "fx_revaluation_account_missing"


async def test_the_cash_basis_view_ignores_the_pair(world) -> None:
    bill = await _posted_bill(world)
    await _run(world, "0.90")

    result = await CashBasisService.recognise(
        world.db, world.entity, PERIOD_END + timedelta(days=1)
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    bill_docs = [
        d for d in result.documents if d.side == "AP" and d.transaction_id == bill.id
    ]
    assert len(bill_docs) == 1
    assert bill_docs[0].outstanding == bill_docs[0].gross  # untouched
    # The pair's own journals must not masquerade as a bill or a payment.
    assert all(
        d.transaction_id == bill.id for d in result.documents if d.side == "AP"
    )


async def test_settling_on_the_period_end_is_refused(world) -> None:
    bill = await _posted_bill(world)
    await _run(world, "0.90")

    with pytest.raises(Exception) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=PERIOD_END,
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert getattr(refused.value, "error_type", None) == (
        "fx_settlement_after_revaluation"
    )
    assert refused.value.status_code == 409


async def test_settling_on_the_reversal_day_realises_the_original_ap(
    world,
) -> None:
    bill = await _posted_bill(world)
    await _run(world, "0.90")

    settlement = await BillSettlementService.settle_bill(
        world.db,
        bill.id,
        BillSettle(
            settled_on=PERIOD_END + timedelta(days=1),
            amount_base=82000,
            bank_account_code="1010",
        ),
    )

    assert settlement.ap_base == 85000
    assert settlement.fx_difference == 3000


async def test_skipped_lists_bills_only_not_foreign_invoices(world) -> None:
    from src.services.invoice_service import InvoiceService
    from src.validators.invoice import InvoiceCreate, InvoiceLineCreate

    await _posted_bill(world)
    invoice = await InvoiceService.create_invoice(
        world.db,
        InvoiceCreate(
            contact_id=world.customer.id,
            entity_id=world.entity.id,
            issue_date=TODAY,
            due_date=TODAY + timedelta(days=30),
            currency="EUR",
            exchange_rate="0.85",
            lines=[
                InvoiceLineCreate(
                    description="Consulting",
                    quantity=1,
                    unit_price=1000,
                    vat_rate="20%",
                    revenue_account_code="4000",
                )
            ],
        ),
    )
    from src.models.invoice import Invoice

    outcome = await InvoiceService.approve_invoice(world.db, invoice.id, None, system_reason="test")
    assert outcome["status"] == "posted"
    stored = await world.db.get(Invoice, invoice.id)
    stored.status = "sent"
    await world.db.commit()

    result = await _run(world, "0.90")

    assert len(result.created) == 1
    assert result.skipped == []  # the invoice is not a bill and is not reported


async def test_a_later_period_names_the_latest_first_allowed_date(world) -> None:
    bill = await _posted_bill(world)
    await _run(world, "0.90")
    second_end = PERIOD_END + timedelta(days=30)
    await BillFxRevaluationService.run(
        world.db,
        period_end=second_end,
        rates={"EUR": "0.95"},
        entity_id=world.entity.id,
    )

    with pytest.raises(Exception) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=PERIOD_END + timedelta(days=1),
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "fx_settlement_after_revaluation"
    assert (second_end + timedelta(days=1)).isoformat() in refused.value.message


async def test_a_null_scope_revaluation_row_is_still_ignored(world) -> None:
    bill = await _posted_bill(world)
    await _run(world, "0.90")
    row = (
        await world.db.execute(select(BillFxRevaluation))
    ).scalars().one()
    row.entity_id = None
    await world.db.commit()

    result = await CashBasisService.recognise(
        world.db, world.entity, PERIOD_END + timedelta(days=1)
    )

    ap_docs = [d for d in result.documents if d.side == "AP"]
    assert [d.transaction_id for d in ap_docs] == [bill.id]
    assert result.complete is True, [u.reason for u in result.unclassified]
