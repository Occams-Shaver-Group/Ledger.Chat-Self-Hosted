"""F64-3b-2 — settling a foreign supplier bill and the realised difference.

Contract `docs/loop/f64/CONTRACT-F64-3b-2.md`. Runs the real
BillSettlementService, TransactionService and CashBasisService against the
F57 SQLite world.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, text

from src.models.account import Account
from src.models.bill_settlement import BillSettlement
from src.models.contact import Contact
from src.models.transaction import Posting, Transaction
from src.services.bill_settlement import (
    BillSettlementError,
    BillSettlementService,
)
from src.services.cash_basis import CashBasisService
from src.services.transaction_service import TransactionService
from src.validators.transaction import (
    BillSettle,
    PostingCreate,
    TransactionCreate,
)
from tests.integration.test_f57_chat_sale_invoice import (
    NOW,
    TODAY,
    _make_world,
)

RATE_E8 = 85000000  # 0.85 base minor per document minor × 1e8


@pytest.fixture
async def world():
    w = await _make_world()
    for code, name, category, type_ in (
        ("1010", "Bank Current Account", "Asset", "Bank"),
        ("2000", "Accounts Payable", "Liability", "CurrentLiability"),
        ("5000", "Office Costs", "Expense", "Expense"),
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
    supplier = Contact(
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
    w.db.add(supplier)
    await w.db.commit()
    w.supplier = supplier
    try:
        yield w
    finally:
        await w.db.close()
        await w.engine.dispose()


async def _account(world, code: str) -> Account:
    return (
        await world.db.execute(
            select(Account).where(
                Account.code == code,
                Account.entity_id == world.entity.id,
            )
        )
    ).scalar_one()


async def _posted_bill(
    world,
    *,
    net: int = 100000,
    currency: str = "EUR",
    rate_e8: int = RATE_E8,
    post: bool = True,
) -> Transaction:
    """A supplier bill: DR expense, CR AP, in a foreign currency."""
    expense = await _account(world, "5000")
    ap = await _account(world, "2000")
    bill = await TransactionService.create_transaction(
        world.db,
        TransactionCreate(
            description="Bill INV-EUR-1 from Nordlicht GmbH",
            contact_id=world.supplier.id,
            currency=currency,
            effective_date=TODAY,
            document_reference="INV-EUR-1",
            counterparty_required=True,
            postings=[
                PostingCreate(
                    account_id=expense.id,
                    debit_amount=net,
                    description="Consulting",
                ),
                PostingCreate(
                    account_id=ap.id,
                    credit_amount=net,
                    description="Bill INV-EUR-1",
                ),
            ],
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=world.entity.id,
        rate_e8=None if currency == "GBP" else rate_e8,
        document_total=net,
    )
    if post:
        await TransactionService.post_transaction(
            world.db, bill.id, entity_id=world.entity.id
        )
        bill = await world.db.get(Transaction, bill.id)
    return bill


async def _postings(world, transaction_id: uuid.UUID) -> dict[str, int]:
    rows = (
        await world.db.execute(
            select(Posting).where(Posting.transaction_id == transaction_id)
        )
    ).scalars().all()
    accounts = {
        a.id: a.code
        for a in (await world.db.execute(select(Account))).scalars().all()
    }
    signed: dict[str, int] = {}
    for row in rows:
        code = accounts[row.account_id]
        signed[code] = signed.get(code, 0) + row.debit_amount - row.credit_amount
    return signed


async def test_paying_less_than_ap_posts_a_realised_gain(world) -> None:
    bill = await _posted_bill(world)

    settlement = await BillSettlementService.settle_bill(
        world.db,
        bill.id,
        BillSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=82000,  # £820 paid against £850 AP
            bank_account_code="1010",
        ),
    )

    assert settlement.ap_base == 85000  # €1,000.00 × 0.85
    assert settlement.amount_base == 82000
    assert settlement.fx_difference == 3000

    assert await _postings(world, settlement.payment_transaction_id) == {
        "2000": 85000,
        "1010": -82000,
        "4900": -3000,
    }

    row = (
        await world.db.execute(
            select(BillSettlement).where(
                BillSettlement.bill_transaction_id == bill.id
            )
        )
    ).scalar_one()
    assert row.fx_difference == 3000
    assert row.ap_base == 85000


async def test_paying_more_than_ap_debits_exchange_loss(world) -> None:
    bill = await _posted_bill(world)

    settlement = await BillSettlementService.settle_bill(
        world.db,
        bill.id,
        BillSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=88000,
            bank_account_code="1010",
        ),
    )

    assert settlement.fx_difference == -3000
    assert await _postings(world, settlement.payment_transaction_id) == {
        "2000": 85000,
        "5900": 3000,
        "1010": -88000,
    }


async def test_settling_twice_is_refused(world) -> None:
    bill = await _posted_bill(world)
    body = BillSettle(
        settled_on=TODAY + timedelta(days=10),
        amount_base=82000,
        bank_account_code="1010",
    )
    await BillSettlementService.settle_bill(world.db, bill.id, body)

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(world.db, bill.id, body)
    assert refused.value.error_type == "bill_already_settled"
    assert refused.value.status_code == 409


async def test_an_unsettled_bill_answers_none(world) -> None:
    bill = await _posted_bill(world)
    assert await BillSettlementService.get_settlement(world.db, bill.id) is None


async def test_a_draft_bill_cannot_be_settled(world) -> None:
    bill = await _posted_bill(world, post=False)

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "bill_not_posted"


async def test_an_ap_only_journal_is_not_a_bill(world) -> None:
    ar = await _account(world, "1100")
    ap = await _account(world, "2000")
    journal = await TransactionService.create_transaction(
        world.db,
        TransactionCreate(
            description="Reclassification",
            contact_id=world.supplier.id,
            currency="EUR",
            effective_date=TODAY,
            postings=[
                PostingCreate(account_id=ar.id, debit_amount=1000),
                PostingCreate(account_id=ap.id, credit_amount=1000),
            ],
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=world.entity.id,
        rate_e8=RATE_E8,
        document_total=1000,
    )
    await TransactionService.post_transaction(
        world.db, journal.id, entity_id=world.entity.id
    )

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            journal.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=800,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "bill_not_a_bill"


async def test_a_same_currency_bill_has_no_settlement(world) -> None:
    bill = await _posted_bill(world, currency="GBP", rate_e8=None)

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=100000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "fx_settlement_requires_foreign"


async def test_a_reversed_bill_cannot_be_settled(world) -> None:
    bill = await _posted_bill(world)
    bill.status = "reversed"
    await world.db.commit()

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "bill_reversed"


async def test_an_unknown_bank_account_is_refused_by_name(world) -> None:
    bill = await _posted_bill(world)

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=82000,
                bank_account_code="9999",
            ),
        )
    assert refused.value.error_type == "bill_bank_account_missing"


async def test_a_missing_exchange_account_is_refused_by_name(world) -> None:
    bill = await _posted_bill(world)
    gain = await _account(world, "4900")
    await world.db.delete(gain)
    await world.db.commit()

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "bill_fx_account_missing"


async def test_the_payment_is_not_a_bill(world) -> None:
    bill = await _posted_bill(world)
    settlement = await BillSettlementService.settle_bill(
        world.db,
        bill.id,
        BillSettle(
            settled_on=TODAY,
            amount_base=82000,
            bank_account_code="1010",
        ),
    )

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            settlement.payment_transaction_id,
            BillSettle(
                settled_on=TODAY,
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "bill_is_settlement"


async def test_the_cash_basis_view_recognises_the_bill_and_the_gain(
    world,
) -> None:
    bill = await _posted_bill(world)
    settlement = await BillSettlementService.settle_bill(
        world.db,
        bill.id,
        BillSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=82000,
            bank_account_code="1010",
        ),
    )

    result = await CashBasisService.recognise(
        world.db, world.entity, TODAY + timedelta(days=30)
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    bill_doc = next(d for d in result.documents if d.transaction_id == bill.id)
    assert bill_doc.outstanding == 0
    expense = sum(
        r.amount for r in result.recognitions if r.account.category == "Expense"
    )
    assert expense == 85000  # the bill's net, recognised when paid
    fx = [r for r in result.recognitions if r.source == "fx_realised"]
    assert [(r.account.code, r.amount) for r in fx] == [("4900", 3000)]
    assert all(r.date == settlement.settled_on for r in fx)


def test_the_settlement_amount_must_be_positive() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        BillSettle(
            settled_on=TODAY,
            amount_base=0,
            bank_account_code="1010",
        )


async def test_a_foreign_bill_without_a_rate_is_refused_by_name(world) -> None:
    bill = await _posted_bill(world)
    # A pre-F64 legacy row: foreign currency, no rate recorded.
    await world.db.execute(
        text("UPDATE transactions SET exchange_rate_e8 = NULL WHERE id = :id"),
        {"id": bill.id.hex},
    )
    await world.db.commit()
    world.db.expunge_all()

    with pytest.raises(BillSettlementError) as refused:
        await BillSettlementService.settle_bill(
            world.db,
            bill.id,
            BillSettle(
                settled_on=TODAY,
                amount_base=82000,
                bank_account_code="1010",
            ),
        )
    assert refused.value.error_type == "bill_missing_exchange_rate"


async def test_a_pinned_bill_does_not_disturb_another_contacts_fifo(
    world,
) -> None:
    second = Contact(
        id=uuid.uuid4(),
        entity_id=world.entity.id,
        type="supplier",
        name="Andere Firma AG",
        company=None,
        email=None,
        phone=None,
        address_line1="2 Bahnhofstrasse",
        address_line2=None,
        city="Berlin",
        postcode="10115",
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
    world.db.add(second)
    await world.db.commit()

    first_bill = await _posted_bill(world)
    expense = await _account(world, "5000")
    ap = await _account(world, "2000")
    bank = await _account(world, "1010")
    second_bill = await TransactionService.create_transaction(
        world.db,
        TransactionCreate(
            description="Bill INV-EUR-2 from Andere Firma AG",
            contact_id=second.id,
            currency="EUR",
            effective_date=TODAY,
            document_reference="INV-EUR-2",
            counterparty_required=True,
            postings=[
                PostingCreate(account_id=expense.id, debit_amount=100000),
                PostingCreate(account_id=ap.id, credit_amount=100000),
            ],
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=world.entity.id,
        rate_e8=RATE_E8,
        document_total=100000,
    )
    await TransactionService.post_transaction(
        world.db, second_bill.id, entity_id=world.entity.id
    )
    # An ordinary, unallocated payment to the OTHER supplier.
    payment = await TransactionService.create_transaction(
        world.db,
        TransactionCreate(
            description="Part payment to Andere Firma AG",
            contact_id=second.id,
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

    await BillSettlementService.settle_bill(
        world.db,
        first_bill.id,
        BillSettle(
            settled_on=TODAY + timedelta(days=10),
            amount_base=82000,
            bank_account_code="1010",
        ),
    )

    result = await CashBasisService.recognise(
        world.db, world.entity, TODAY + timedelta(days=30)
    )
    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    by_bill = {d.transaction_id: d for d in result.documents if d.side == "AP"}
    assert by_bill[first_bill.id].outstanding == 0
    assert by_bill[second_bill.id].outstanding == 45000  # 85,000 − 40,000
