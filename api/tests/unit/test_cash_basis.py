"""F64-1 — the settlement view: classification, FIFO, rounding, disclosure.

Hand-built rows, no database: :meth:`CashBasisService.derive` is a pure
function of the rows, so every accounting rule in Contract F64-1 A is asserted
directly against it.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from src.services.cash_basis import CashBasisService

CONTACT = uuid.UUID("11111111-1111-1111-1111-111111111111")
CONTACT_B = uuid.UUID("22222222-2222-2222-2222-222222222222")

BANK = SimpleNamespace(
    id=uuid.uuid4(), code="1010", name="Bank Current Account",
    category="Asset", type="Bank",
)
AR = SimpleNamespace(
    id=uuid.uuid4(), code="1100", name="Trade Debtors",
    category="Asset", type="CurrentAsset",
)
AP = SimpleNamespace(
    id=uuid.uuid4(), code="2000", name="Trade Creditors",
    category="Liability", type="CurrentLiability",
)
VAT_OUT = SimpleNamespace(
    id=uuid.uuid4(), code="2210", name="Output VAT",
    category="Liability", type="CurrentLiability",
)
VAT_IN = SimpleNamespace(
    id=uuid.uuid4(), code="2220", name="Input VAT",
    category="Liability", type="CurrentLiability",
)
REV = SimpleNamespace(
    id=uuid.uuid4(), code="4000", name="Sales", category="Revenue", type="Revenue"
)
REV2 = SimpleNamespace(
    id=uuid.uuid4(), code="4010", name="Sales 5%", category="Revenue", type="Revenue"
)
EXP = SimpleNamespace(
    id=uuid.uuid4(), code="5000", name="Office Costs",
    category="Expense", type="Expense",
)
BAD_DEBT = SimpleNamespace(
    id=uuid.uuid4(), code="6600", name="Bad Debts",
    category="Expense", type="Expense",
)
DEPRECIATION = SimpleNamespace(
    id=uuid.uuid4(), code="6500", name="Depreciation",
    category="Expense", type="Expense",
)
ACC_DEP = SimpleNamespace(
    id=uuid.uuid4(), code="1360", name="Accumulated Depreciation",
    category="Asset", type="FixedAsset",
)


def posting(account: SimpleNamespace, debit: int = 0, credit: int = 0) -> SimpleNamespace:
    return SimpleNamespace(
        account=account,
        account_id=account.id,
        debit_amount=debit,
        credit_amount=credit,
    )


def txn(
    day: date,
    postings: list[SimpleNamespace],
    *,
    contact_id: uuid.UUID | None = CONTACT,
    currency: str = "GBP",
    reference: str | None = None,
    hour: int = 12,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        effective_date=day,
        recorded_at=datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc),
        created_at=datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc),
        contact_id=contact_id,
        currency=currency,
        reference=reference,
        total_amount=sum(p.debit_amount for p in postings),
        status="posted",
        postings=postings,
    )


def invoice(
    txn_row: SimpleNamespace,
    *,
    status: str = "sent",
    paid_at: datetime | None = None,
    reference: str = "INV-2026-0001",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        transaction_id=txn_row.id,
        status=status,
        paid_at=paid_at,
        reference=reference,
        contact=SimpleNamespace(name="Acme Widgets"),
    )


def invoice_txn(day: date, net: int, vat: int, **kwargs) -> SimpleNamespace:
    return txn(
        day,
        [
            posting(AR, debit=net + vat),
            posting(REV, credit=net),
            posting(VAT_OUT, credit=vat),
        ],
        **kwargs,
    )


def receipt_txn(day: date, amount: int, **kwargs) -> SimpleNamespace:
    return txn(
        day,
        [posting(BANK, debit=amount), posting(AR, credit=amount)],
        **kwargs,
    )


def _request(start: date, end: date):
    from src.validators.report import ReportRunRequest

    return ReportRunRequest(
        template_name="profit_and_loss", start_date=start, end_date=end
    )


def derive(transactions, invoices=None, contact_names=None):
    return CashBasisService.derive(
        transactions=transactions,
        invoices=invoices or {},
        contact_names=contact_names or {CONTACT: "Acme Widgets"},
        ar_id=AR.id,
        ap_id=AP.id,
        entity_currency="GBP",
    )


def revenue_of(result) -> int:
    return CashBasisService._sum_amounts(result.recognitions).revenue


def expenses_of(result) -> int:
    return CashBasisService._sum_amounts(result.recognitions).expenses


# ---------------------------------------------------------------------------
# Revenue: the line net, never the gross receipt
# ---------------------------------------------------------------------------


def test_a_paid_invoice_recognises_the_line_net_and_never_the_vat() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    paid = invoice(inv, status="paid", paid_at=datetime(2026, 2, 10, 9, tzinfo=timezone.utc))

    result = derive([inv], {inv.id: paid})

    assert revenue_of(result) == 1000  # never 1200
    assert [r.date for r in result.recognitions] == [date(2026, 2, 10)]
    assert all(r.account.code != "2210" for r in result.recognitions)


def test_two_receipts_recognise_the_invoice_in_two_portions() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    first = receipt_txn(date(2026, 2, 1), 600)
    second = receipt_txn(date(2026, 3, 1), 600)

    result = derive([inv, first, second])

    assert revenue_of(result) == 1000
    assert sorted(r.date for r in result.recognitions) == [
        date(2026, 2, 1),
        date(2026, 3, 1),
    ]
    assert [r.amount for r in result.recognitions] == [500, 500]


def test_a_mixed_rate_partial_is_allocated_by_net_and_sums_exactly() -> None:
    inv = txn(
        date(2026, 1, 1),
        [
            posting(AR, debit=1305),
            posting(REV, credit=1000),
            posting(REV2, credit=100),
            posting(VAT_OUT, credit=205),
        ],
    )
    receipt = receipt_txn(date(2026, 2, 1), 435)

    result = derive([inv, receipt])

    amounts = {r.account.code: r.amount for r in result.recognitions}
    # Target = half_up(1100 * 435 / 1305) = 367; pro-rata over the two net
    # legs floors to 333 + 33, and the largest-remainder tie breaks on the
    # account code, so 4000 takes the extra penny.
    assert amounts == {"4000": 334, "4010": 33}
    assert sum(amounts.values()) == 367


def test_full_settlement_of_a_mixed_rate_invoice_recognises_each_net_exactly() -> None:
    inv = txn(
        date(2026, 1, 1),
        [
            posting(AR, debit=1305),
            posting(REV, credit=1000),
            posting(REV2, credit=100),
            posting(VAT_OUT, credit=205),
        ],
    )
    receipt = receipt_txn(date(2026, 2, 1), 1305)

    result = derive([inv, receipt])

    amounts = {r.account.code: r.amount for r in result.recognitions}
    assert amounts == {"4000": 1000, "4010": 100}


# ---------------------------------------------------------------------------
# FIFO and deposits
# ---------------------------------------------------------------------------


def test_fifo_settles_the_oldest_invoice_first_then_the_next() -> None:
    january = invoice_txn(date(2026, 1, 5), net=100, vat=20)
    march = invoice_txn(date(2026, 3, 5), net=200, vat=40)
    receipt = receipt_txn(date(2026, 2, 1), 150)

    result = derive([january, march, receipt])

    by_doc = {
        doc.transaction_id: sum(r.amount for r in doc.recognitions)
        for doc in result.documents
    }
    assert by_doc[january.id] == 100  # fully settled first (gross 120)
    # The 30 surplus settles 30 of March's 240 gross = 25 of its 200 net.
    assert by_doc[march.id] == 25
    assert {r.date for r in result.recognitions} == {date(2026, 2, 1)}


def test_a_deposit_settles_a_later_invoice_at_the_receipt_date() -> None:
    deposit = receipt_txn(date(2026, 1, 5), 120)
    inv = invoice_txn(date(2026, 3, 5), net=100, vat=20)
    paid = invoice(inv, status="paid", paid_at=datetime(2026, 3, 15, tzinfo=timezone.utc))

    result = derive([deposit, inv], {inv.id: paid})

    # One recognition, at the deposit date — and nothing at paid_at.
    assert [(r.date, r.amount) for r in result.recognitions] == [
        (date(2026, 1, 5), 100)
    ]


def test_a_declaration_then_a_receipt_recognises_once_at_the_receipt() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    paid = invoice(inv, status="paid", paid_at=datetime(2026, 1, 31, tzinfo=timezone.utc))
    receipt = receipt_txn(date(2026, 2, 10), 1200)

    result = derive([inv, receipt], {inv.id: paid})

    assert [(r.date, r.amount) for r in result.recognitions] == [
        (date(2026, 2, 10), 1000)
    ]
    assert CashBasisService._sum_amounts(
        [r for r in result.recognitions if r.source == "declared_paid"]
    ).revenue == 0


def test_an_unapplied_receipt_is_income_at_the_receipt_date() -> None:
    receipt = receipt_txn(date(2026, 2, 1), 250)

    result = derive([receipt])

    assert revenue_of(result) == 250
    assert [r.account.code for r in result.recognitions] == [
        "unapplied_customer_receipts"
    ]
    assert result.recognitions[0].date == date(2026, 2, 1)


# ---------------------------------------------------------------------------
# Credit notes, refunds and write-offs
# ---------------------------------------------------------------------------


def test_a_credit_note_reduces_revenue_when_the_refund_settles_it() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    full = receipt_txn(date(2026, 1, 20), 1200)
    credit = txn(
        date(2026, 2, 1),
        [
            posting(AR, credit=360),
            posting(REV, debit=300),
            posting(VAT_OUT, debit=60),
        ],
    )
    refund = txn(
        date(2026, 2, 5),
        [posting(AR, debit=360), posting(BANK, credit=360)],
    )

    result = derive([inv, full, credit, refund])

    assert revenue_of(result) == 700  # 1000 recognised, then -300 on the refund


def test_an_unrefunded_credit_note_does_not_reduce_recognised_revenue() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    receipt = receipt_txn(date(2026, 1, 20), 840)
    credit = txn(
        date(2026, 2, 1),
        [
            posting(AR, credit=360),
            posting(REV, debit=300),
            posting(VAT_OUT, debit=60),
        ],
    )

    result = derive([inv, receipt, credit])

    # 840/1200 of the invoice = 700; the credit note has no cash yet.
    assert revenue_of(result) == 700


def test_a_write_off_is_excluded_and_disclosed_never_recognised() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=100, vat=20)
    write_off = txn(
        date(2026, 6, 1),
        [posting(BAD_DEBT, debit=120), posting(AR, credit=120)],
    )

    result = derive([inv, write_off])

    assert revenue_of(result) == 0
    reasons = {(e.account_code, e.reason) for e in result.exclusions}
    assert ("6600", "write_off") in reasons


# ---------------------------------------------------------------------------
# The expense side
# ---------------------------------------------------------------------------


def test_a_bill_is_recognised_when_the_payment_settles_it() -> None:
    bill = txn(
        date(2026, 1, 1),
        [
            posting(EXP, debit=500),
            posting(VAT_IN, debit=100),
            posting(AP, credit=600),
        ],
    )
    payment = txn(
        date(2026, 2, 1),
        [posting(AP, debit=600), posting(BANK, credit=600)],
    )

    result = derive([bill, payment])

    assert expenses_of(result) == 500
    assert [(r.date, r.amount) for r in result.recognitions] == [
        (date(2026, 2, 1), 500)
    ]


def test_a_card_purchase_is_recognised_at_its_own_date() -> None:
    purchase = txn(
        date(2026, 2, 1),
        [
            posting(EXP, debit=100),
            posting(VAT_IN, debit=20),
            posting(BANK, credit=120),
        ],
    )

    result = derive([purchase])

    assert expenses_of(result) == 100
    assert result.recognitions[0].source == "direct_cash"


def test_a_non_cash_journal_is_excluded_and_disclosed() -> None:
    depreciation = txn(
        date(2026, 3, 1),
        [posting(DEPRECIATION, debit=50), posting(ACC_DEP, credit=50)],
    )

    result = derive([depreciation])

    assert result.recognitions == []
    assert [(e.account_code, e.reason, e.amount) for e in result.exclusions] == [
        ("6500", "non_cash_journal", 50)
    ]


# ---------------------------------------------------------------------------
# Determinism and stability
# ---------------------------------------------------------------------------


def test_two_runs_over_the_same_rows_are_identical() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    paid = invoice(inv, status="paid", paid_at=datetime(2026, 2, 10, tzinfo=timezone.utc))
    receipt = receipt_txn(date(2026, 2, 1), 600)
    purchase = txn(
        date(2026, 2, 3),
        [posting(EXP, debit=100), posting(VAT_IN, debit=20), posting(BANK, credit=120)],
    )
    rows = [inv, receipt, purchase]

    first = derive(rows, {inv.id: paid})
    second = derive(rows, {inv.id: paid})

    request = _request(date(2026, 1, 1), date(2026, 12, 31))
    assert (
        CashBasisService._disclosure(first, request).model_dump()
        == CashBasisService._disclosure(second, request).model_dump()
    )


def test_a_later_receipt_for_another_contact_does_not_move_a_closed_window() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    receipt = receipt_txn(date(2026, 1, 15), 1200)
    later = receipt_txn(date(2026, 6, 1), 500, contact_id=CONTACT_B)

    before = derive([inv, receipt])
    after = derive([inv, receipt, later])

    def window_total(result):
        return sum(
            r.amount
            for r in result.recognitions
            if r.account.category == "Revenue"
            and date(2026, 1, 1) <= r.date <= date(2026, 3, 31)
        )

    assert window_total(before) == window_total(after) == 1000


# ---------------------------------------------------------------------------
# FX and completeness
# ---------------------------------------------------------------------------


def test_a_foreign_currency_row_is_excluded_and_marks_the_report_incomplete() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200, currency="USD")

    result = derive([inv])

    assert result.recognitions == []
    assert result.complete is False
    assert [(row.currency, row.amount) for row in result.fx_excluded] == [
        ("USD", 1200)
    ]


@pytest.mark.parametrize("code", ["1100", "2000"])
@pytest.mark.asyncio
async def test_a_control_account_with_the_wrong_type_is_refused(code: str) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from src.services.cash_basis import ControlAccountMismatchError

    entity = SimpleNamespace(id=uuid.uuid4(), currency="GBP")
    wrong = SimpleNamespace(category="Asset", type="Bank", code=code, name="Wrong")
    result = MagicMock()
    result.scalars.return_value.first.return_value = wrong
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)

    with pytest.raises(ControlAccountMismatchError):
        category = "Asset" if code == "1100" else "Liability"
        await CashBasisService._control_account(
            db, entity, code, category, {"CurrentAsset"}
        )


# ---------------------------------------------------------------------------
# Verification findings 1, 2, 6, 9, 10 and 14 — the flows that must not
# over-recognise
# ---------------------------------------------------------------------------


def _expense_bill(day: date, net: int, vat: int, **kwargs) -> SimpleNamespace:
    return txn(
        day,
        [
            posting(EXP, debit=net),
            posting(VAT_IN, debit=vat),
            posting(AP, credit=net + vat),
        ],
        **kwargs,
    )


def _payment(day: date, amount: int, **kwargs) -> SimpleNamespace:
    return txn(
        day,
        [posting(AP, debit=amount), posting(BANK, credit=amount)],
        **kwargs,
    )


def test_a_receipt_never_settles_a_credit_note() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    credit = txn(
        date(2026, 2, 1),
        [
            posting(AR, credit=1200),
            posting(REV, debit=1000),
            posting(VAT_OUT, debit=200),
        ],
    )
    receipt = receipt_txn(date(2026, 3, 1), 1200)

    result = derive([inv, credit, receipt])

    by_kind = {doc.kind: doc for doc in result.documents}
    assert by_kind["sales_invoice"].outstanding == 0
    assert by_kind["sales_credit_note"].outstanding == 1200  # untouched
    # The receipt paid the invoice; the credit note has had no cash.
    assert revenue_of(result) == 1000


def test_a_refund_settles_the_credit_note_and_reports_its_own_source() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    full = receipt_txn(date(2026, 1, 20), 1200)
    credit = txn(
        date(2026, 2, 1),
        [
            posting(AR, credit=360),
            posting(REV, debit=300),
            posting(VAT_OUT, debit=60),
        ],
    )
    refund = txn(
        date(2026, 2, 5),
        [posting(AR, debit=360), posting(BANK, credit=360)],
    )

    result = derive([inv, full, credit, refund])
    disclosure = CashBasisService._disclosure(
        result, _request(date(2026, 1, 1), date(2026, 3, 31))
    )

    assert revenue_of(result) == 700
    note = [
        s for s in disclosure.settlements
        if s.document_kind == "sales_credit_note"
    ]
    assert len(note) == 1
    assert note[0].settled_by == "refund"


def test_an_unapplied_refund_reduces_revenue_never_increases_it() -> None:
    inv = invoice_txn(date(2026, 1, 1), net=1000, vat=200)
    full = receipt_txn(date(2026, 1, 20), 1200)
    refund = txn(
        date(2026, 2, 5),
        [posting(AR, debit=360), posting(BANK, credit=360)],
    )

    result = derive([inv, full, refund])

    assert revenue_of(result) == 1000 - 360


def test_an_unapplied_supplier_refund_reduces_expense() -> None:
    bill = _expense_bill(date(2026, 1, 1), net=500, vat=100)
    payment = _payment(date(2026, 2, 1), 600)
    refund = txn(
        date(2026, 3, 1),
        [posting(AP, credit=100), posting(BANK, debit=100)],
    )

    result = derive([bill, payment, refund])

    assert expenses_of(result) == 400  # 500 paid out, 100 came back


def test_a_vat_only_document_never_turns_cash_into_revenue() -> None:
    # AR 200 / VAT 200: no net P&L leg at all.
    weird = txn(
        date(2026, 1, 1),
        [posting(AR, debit=200), posting(VAT_OUT, credit=200)],
    )
    receipt = receipt_txn(date(2026, 2, 1), 200)

    result = derive([weird, receipt])

    assert result.complete is False
    assert revenue_of(result) == 0  # withheld, never booked as income
    assert result.unapplied and result.unapplied[0].amount == 200


def test_exclusion_counts_count_journals_not_postings() -> None:
    write_off = txn(
        date(2026, 6, 1),
        [posting(BAD_DEBT, debit=120), posting(AR, credit=120)],
    )

    result = derive([write_off])

    assert [(e.account_code, e.reason, e.count) for e in result.exclusions] == [
        ("6600", "write_off", 1)
    ]


def test_a_bill_paid_in_full_recognises_the_expense_once() -> None:
    bill = _expense_bill(date(2026, 1, 1), net=500, vat=100)
    payment = _payment(date(2026, 2, 1), 600)

    result = derive([bill, payment])

    assert expenses_of(result) == 500
    assert [r.date for r in result.recognitions] == [date(2026, 2, 1)]


# ---------------------------------------------------------------------------
# F64-3b — an explicit allocation pins a receipt to its invoice
# ---------------------------------------------------------------------------

GAIN = SimpleNamespace(
    id=uuid.uuid4(), code="4900", name="Exchange Gain (realised)",
    category="Revenue", type="Revenue",
)


def _foreign_document_txn(day: date) -> SimpleNamespace:
    """The BASE journal of a €1,200 invoice at 0.85: AR 1020, revenue 850,
    VAT 170 (F64-3a). The row is EUR but carries its rate."""
    row = txn(
        day,
        [
            posting(AR, debit=1020),
            posting(REV, credit=850),
            posting(VAT_OUT, credit=170),
        ],
        currency="EUR",
    )
    row.exchange_rate_e8 = 85_000_000
    return row


def test_an_allocated_receipt_clears_its_invoice_despite_the_fx_gain() -> None:
    doc_txn = _foreign_document_txn(date(2026, 1, 5))
    doc = invoice(doc_txn, status="paid", paid_at=datetime(2026, 2, 10, tzinfo=timezone.utc))
    # £1,050 received against £1,020 AR: the extra £30 is a realised gain.
    receipt = txn(
        date(2026, 2, 10),
        [
            posting(BANK, debit=1050),
            posting(AR, credit=1020),
            posting(GAIN, credit=30),
        ],
    )

    result = CashBasisService.derive(
        transactions=[doc_txn, receipt],
        invoices={doc_txn.id: doc},
        contact_names={CONTACT: "Acme Widgets"},
        ar_id=AR.id,
        ap_id=AP.id,
        entity_currency="GBP",
        allocations={receipt.id: doc.id},
    )

    assert result.complete is True, [u.reason for u in result.unclassified]
    assert result.unapplied == []
    assert result.documents[0].outstanding == 0
    assert revenue_of(result) == 880  # 850 net + 30 realised gain
    fx = [r for r in result.recognitions if r.source == "fx_realised"]
    assert [(r.account.code, r.amount) for r in fx] == [("4900", 30)]
    assert all(r.date == date(2026, 2, 10) for r in fx)


def test_without_an_allocation_the_gain_leg_is_unclassified_not_guessed() -> None:
    """The pin is what makes it work: a receipt carrying a P&L leg cannot be
    matched by amount alone, so the FIFO path refuses to guess."""
    doc_txn = _foreign_document_txn(date(2026, 1, 5))
    doc = invoice(doc_txn, status="paid", paid_at=datetime(2026, 2, 10, tzinfo=timezone.utc))
    receipt = txn(
        date(2026, 2, 10),
        [
            posting(BANK, debit=1050),
            posting(AR, credit=1020),
            posting(GAIN, credit=30),
        ],
    )

    result = CashBasisService.derive(
        transactions=[doc_txn, receipt],
        invoices={doc_txn.id: doc},
        contact_names={CONTACT: "Acme Widgets"},
        ar_id=AR.id,
        ap_id=AP.id,
        entity_currency="GBP",
    )

    assert result.complete is False
    assert [u.transaction_id for u in result.unclassified] == [receipt.id]
