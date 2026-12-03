"""F63-4b section A/B — the counting rule and the sales-tax return.

The rule this file pins is the one every endpoint uses:

    posted  ⇔ invoices.transaction_id IS NOT NULL   (F55: posted ⇔ approved)
    never      invoices.status = 'cancelled'
    inside     invoices.issue_date BETWEEN period_start AND period_end

and the tax is the STORED ``invoice_lines.vat_amount``, never a rate
recomputed. A draft and a cancelled invoice are fed into the aggregation on
purpose: if either were counted, ``tax_collected`` would double and the
per-jurisdiction ``invoice_count`` would rise, so the assertions fail.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.account import Account
from src.models.invoice import CreditNote, Invoice
from src.models.tax import EntityTaxRegistration, TaxJurisdiction
from src.services.tax_return_service import (
    EXEMPT_LABEL,
    TaxReturnService,
    counted_invoice_conditions,
    invoice_counts_as_collected,
)

ENTITY_ID = uuid.uuid4()
PERIOD_START = date(2026, 10, 1)
PERIOD_END = date(2026, 12, 31)


# ---------------------------------------------------------------------------
# Fakes — real model instances, so the fields the rule reads are the real ones
# ---------------------------------------------------------------------------


def _entity(tax_system: str = "sales_tax") -> SimpleNamespace:
    return SimpleNamespace(
        id=ENTITY_ID,
        name="Widgets Inc" if tax_system == "sales_tax" else "Widgets Ltd",
        tax_system=tax_system,
        currency="USD" if tax_system == "sales_tax" else "GBP",
    )


def _jurisdiction(
    state: str | None = None,
    rate_bp: int = 0,
    label: str = "",
    country: str = "US",
) -> TaxJurisdiction:
    return TaxJurisdiction(
        id=uuid.uuid4(),
        country=country,
        state=state,
        locality=None,
        label=label,
        rate_bp=rate_bp,
        recoverable=False,
    )


def _registration(jurisdiction: TaxJurisdiction) -> EntityTaxRegistration:
    return EntityTaxRegistration(
        id=uuid.uuid4(),
        entity_id=ENTITY_ID,
        tax_jurisdiction_id=jurisdiction.id,
        registration_number=None,
        is_active=True,
    )


def _invoice(
    *,
    posted: bool = True,
    status: str = "sent",
    issue_date: date = date(2026, 11, 1),
    total: int = 10750,
    invoice_id: uuid.UUID | None = None,
) -> Invoice:
    return Invoice(
        id=invoice_id or uuid.uuid4(),
        transaction_id=uuid.uuid4() if posted else None,
        status=status,
        issue_date=issue_date,
        total=total,
    )


def _line(
    invoice: Invoice,
    *,
    net: int = 10000,
    vat_amount: int = 725,
    jurisdiction: TaxJurisdiction | None = None,
    vat_rate_bp: int | None = 725,
    vat_rate: str = "7.25%",
):
    return SimpleNamespace(
        id=uuid.uuid4(),
        invoice_id=invoice.id,
        quantity=1,
        unit_price=net,
        vat_amount=vat_amount,
        vat_rate_bp=vat_rate_bp,
        vat_rate=vat_rate,
        tax_jurisdiction_id=jurisdiction.id if jurisdiction else None,
    )


def _credit_note(
    invoice: Invoice, total: int, created_at: datetime | None = None
) -> CreditNote:
    return CreditNote(
        id=uuid.uuid4(),
        invoice_id=invoice.id,
        contact_id=uuid.uuid4(),
        total=total,
        created_at=created_at or datetime(2026, 11, 15, tzinfo=timezone.utc),
    )


class _Result:
    """The bits of a SQLAlchemy Result the service reads."""

    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def all(self) -> list:
        return list(self._rows)

    def scalar_one(self):
        return self._rows[0] if self._rows else 0


class _Session:
    """An AsyncSession stand-in: one canned result per execute, in order."""

    def __init__(self, *results) -> None:
        self._results = list(results)
        self.statements: list[str] = []
        self.params: list[dict] = []

    async def execute(self, statement):  # noqa: ANN001 — SQLAlchemy statement
        self.statements.append(str(statement))
        self.params.append(dict(statement.compile().params))
        return self._results.pop(0)


async def _sales_return(
    invoice_lines,
    registrations,
    credit_note_lines,
    *,
    credited=(),
    period_start: date = PERIOD_START,
    period_end: date = PERIOD_END,
):
    db = _Session(
        _Result(invoice_lines),
        _Result(registrations),
        _Result(credit_note_lines),
        # `_load_credited_invoice_ids` — NO date filter, so this is every
        # credit note the entity ever wrote, whenever it was created.
        _Result([(invoice_id,) for invoice_id in credited]),
    )
    return await TaxReturnService.sales_tax_return(
        db,
        entity=_entity(),
        period_start=period_start,
        period_end=period_end,
    )


# ---------------------------------------------------------------------------
# A — posted only, never cancelled, inside the period
# ---------------------------------------------------------------------------


def test_the_counting_rule_itself() -> None:
    posted = _invoice()
    draft = _invoice(posted=False, status="draft")
    cancelled = _invoice(status="cancelled")
    outside = _invoice(issue_date=date(2026, 9, 30))

    assert invoice_counts_as_collected(posted, PERIOD_START, PERIOD_END) is True
    assert invoice_counts_as_collected(draft, PERIOD_START, PERIOD_END) is False
    assert invoice_counts_as_collected(cancelled, PERIOD_START, PERIOD_END) is False
    assert invoice_counts_as_collected(outside, PERIOD_START, PERIOD_END) is False

    # A CANCELLED invoice that carries a credit note still counts: the service
    # that credits an invoice also cancels it, and a refund is not a void.
    assert (
        invoice_counts_as_collected(
            cancelled, PERIOD_START, PERIOD_END, has_credit_note=True
        )
        is True
    )


def test_the_sql_filter_mirrors_the_rule() -> None:
    from sqlalchemy import select

    from src.models.invoice import Invoice as InvoiceModel

    compiled = (
        select(InvoiceModel)
        .where(*counted_invoice_conditions(ENTITY_ID, PERIOD_START, PERIOD_END))
        .compile()
    )
    sql = str(compiled)
    assert "invoices.transaction_id IS NOT NULL" in sql
    assert "invoices.status !=" in sql
    # The bound value, not just the operator: the filter is `cancelled`.
    assert "cancelled" in compiled.params.values()
    # The credit-note EXCEPTION is really in the SQL — an EXISTS against
    # credit_notes keyed on this invoice, and it carries NO date predicate
    # (the note may be created in a later period).
    assert "EXISTS (SELECT credit_notes.id" in sql
    assert "credit_notes.invoice_id = invoices.id" in sql
    credit_note_exists = sql[sql.index("EXISTS (SELECT credit_notes.id") :]
    credit_note_exists = credit_note_exists[: credit_note_exists.index(")")]
    assert "created_at" not in credit_note_exists
    assert "invoices.issue_date >=" in sql
    assert "invoices.issue_date <=" in sql


@pytest.mark.asyncio
async def test_a_draft_and_a_cancelled_invoice_are_not_counted() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio (state + local, blended)")
    posted = _invoice()
    draft = _invoice(posted=False, status="draft")
    cancelled = _invoice(status="cancelled")

    result = await _sales_return(
        [
            (posted, _line(posted, jurisdiction=ohio), ohio),
            (draft, _line(draft, jurisdiction=ohio), ohio),
            (cancelled, _line(cancelled, jurisdiction=ohio), ohio),
        ],
        [(_registration(ohio), ohio)],
        [],
    )

    ohio_row = next(r for r in result.rows if r.tax_jurisdiction_id == ohio.id)
    # 725, not 2175: counting either of the other two would show it.
    assert ohio_row.tax_collected == 725
    assert ohio_row.invoice_count == 1
    assert ohio_row.taxable_net == 10000
    assert result.total_tax_collected == 725


@pytest.mark.asyncio
async def test_an_invoice_outside_the_period_is_not_counted() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    inside = _invoice(issue_date=date(2026, 10, 1))
    before = _invoice(issue_date=date(2026, 9, 30))
    after = _invoice(issue_date=date(2027, 1, 1))

    result = await _sales_return(
        [
            (inside, _line(inside, jurisdiction=ohio), ohio),
            (before, _line(before, jurisdiction=ohio), ohio),
            (after, _line(after, jurisdiction=ohio), ohio),
        ],
        [(_registration(ohio), ohio)],
        [],
    )

    assert result.total_tax_collected == 725


# ---------------------------------------------------------------------------
# A — the STORED vat_amount is the fact
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_stored_vat_amount_is_used_never_recomputed() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice()
    # 7.25% of 10,000 would be 725; the stored amount says 1 and that wins.
    line = _line(invoice, net=10000, vat_amount=1, jurisdiction=ohio, vat_rate_bp=725)

    result = await _sales_return(
        [(invoice, line, ohio)], [(_registration(ohio), ohio)], []
    )

    assert result.rows[0].tax_collected == 1
    assert result.total_taxable_net == 10000


# ---------------------------------------------------------------------------
# A — credit notes: full, partial, floored, zero-total guarded
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_full_credit_note_nets_the_full_tax() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    # `create_credit_note` ALWAYS cancels the original; model the real state.
    invoice = _invoice(total=10725, status="cancelled")
    note = _credit_note(invoice, -10725)

    result = await _sales_return(
        [(invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        [(_registration(ohio), ohio)],
        [(note, invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        credited=[invoice.id],
    )

    row = result.rows[0]
    assert row.tax_collected == 0
    assert row.credit_note_count == 1
    assert result.total_tax_collected == 0


@pytest.mark.asyncio
async def test_a_credited_invoice_still_counts_so_the_credit_can_net() -> None:
    """The real state after `create_credit_note`: the invoice is CANCELLED.

    Excluding every cancelled invoice drops the sale and the subtraction with
    it — a partial credit would report zero (a full credit only reported zero
    by luck). The credit note is the fact that separates a refund from a void.
    """
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice(total=10725, status="cancelled")
    note = _credit_note(invoice, -5362)  # just under half

    result = await _sales_return(
        [(invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        [(_registration(ohio), ohio)],
        [(note, invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        credited=[invoice.id],
    )

    assert result.rows[0].tax_collected == 725 - 362
    assert result.rows[0].credit_note_count == 1


@pytest.mark.asyncio
async def test_an_invoice_credited_in_a_later_period_counts_where_it_was_issued() -> None:
    """F2: the credit-note fact belongs to the INVOICE, not to this period.

    The SQL exception was date-free while the Python mirror's ``credited``
    set only held notes created inside the period, so October (the invoice's
    own month) dropped a sale that November then subtracted: 0 and −725
    instead of +725 / −725.
    """
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice(issue_date=date(2026, 10, 15), status="cancelled", total=10725)
    line = _line(invoice, vat_amount=725, jurisdiction=ohio)
    note = _credit_note(
        invoice, -10725, created_at=datetime(2026, 11, 10, tzinfo=timezone.utc)
    )

    october = await _sales_return(
        [(invoice, line, ohio)],
        [(_registration(ohio), ohio)],
        [],  # no credit note was created in October …
        credited=[invoice.id],  # … but the invoice does carry one
        period_start=date(2026, 10, 1),
        period_end=date(2026, 10, 31),
    )
    assert october.total_tax_collected == 725

    november = await _sales_return(
        [],  # the invoice was issued in October, not fetched here
        [(_registration(ohio), ohio)],
        [(note, invoice, line, ohio)],
        credited=[invoice.id],
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
    )
    assert november.total_tax_collected == -725


@pytest.mark.asyncio
async def test_the_credited_set_query_is_date_free_and_entity_scoped() -> None:
    """F2, asserted on the SQL — the aggregation test alone could not fail.

    The bug was the Python set being period-scoped while the SQL exception was
    not. This pins the loader itself: no ``credit_notes.created_at`` (the fact
    belongs to the invoice, not the period) and the entity scope is applied.
    """
    from src.services.tax_return_service import (
        _load_credit_note_lines,
        _load_credited_invoice_ids,
    )

    db = _Session(_Result([]))
    await _load_credited_invoice_ids(db, ENTITY_ID)
    credited_sql = db.statements[0]
    assert "credit_notes.created_at" not in credited_sql
    assert "invoices.entity_id" in credited_sql

    db = _Session(_Result([]))
    await _load_credit_note_lines(db, ENTITY_ID, PERIOD_START, PERIOD_END)
    subtraction_sql = db.statements[0]
    assert "credit_notes.created_at" in subtraction_sql


@pytest.mark.asyncio
async def test_a_half_credit_note_nets_half_the_tax() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice(total=10725, status="cancelled")
    note = _credit_note(invoice, -5362)  # just under half

    result = await _sales_return(
        [(invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        [(_registration(ohio), ohio)],
        [(note, invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        credited=[invoice.id],
    )

    # floor(725 * 5362 / 10725) = floor(362.46…) = 362, so 725 - 362 remains.
    assert result.rows[0].tax_collected == 725 - 362


@pytest.mark.asyncio
async def test_the_credit_ratio_is_floored_per_jurisdiction() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice(total=1000, status="cancelled")
    note = _credit_note(invoice, -333)

    result = await _sales_return(
        [(invoice, _line(invoice, net=1000, vat_amount=725, jurisdiction=ohio), ohio)],
        [(_registration(ohio), ohio)],
        [(note, invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        credited=[invoice.id],
    )

    # floor(725 * 333 / 1000) = floor(241.425) = 241, not 242.
    assert result.rows[0].tax_collected == 725 - 241


@pytest.mark.asyncio
async def test_a_zero_total_invoice_is_skipped_not_divided_by() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice(total=0, status="cancelled")
    note = _credit_note(invoice, -1)

    result = await _sales_return(
        [(invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        [(_registration(ohio), ohio)],
        [(note, invoice, _line(invoice, vat_amount=725, jurisdiction=ohio), ohio)],
        credited=[invoice.id],
    )

    assert result.rows[0].tax_collected == 725
    assert result.rows[0].credit_note_count == 0


# ---------------------------------------------------------------------------
# B — rows come from active registrations, including zeros; nil row for exempt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_registered_state_with_no_sales_shows_a_zero_row() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio (state + local, blended)")
    california = _jurisdiction("CA", 875, "California (state + local, blended)")
    invoice = _invoice()

    result = await _sales_return(
        [(invoice, _line(invoice, jurisdiction=ohio), ohio)],
        [(_registration(ohio), ohio), (_registration(california), california)],
        [],
    )

    california_row = next(
        r for r in result.rows if r.tax_jurisdiction_id == california.id
    )
    assert california_row.taxable_net == 0
    assert california_row.tax_collected == 0
    assert california_row.invoice_count == 0
    assert california_row.credit_note_count == 0


@pytest.mark.asyncio
async def test_an_exempt_line_gets_the_single_nil_row() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    invoice = _invoice()
    exempt = _line(
        invoice,
        net=50000,
        vat_amount=0,
        jurisdiction=None,
        vat_rate_bp=0,
        vat_rate="exempt",
    )

    result = await _sales_return(
        [(invoice, exempt, None)], [(_registration(ohio), ohio)], []
    )

    nil_rows = [r for r in result.rows if r.tax_jurisdiction_id is None]
    assert len(nil_rows) == 1
    assert nil_rows[0].label == EXEMPT_LABEL
    assert nil_rows[0].rate_bp == 0
    assert nil_rows[0].taxable_net == 50000
    assert nil_rows[0].tax_collected == 0
    assert nil_rows[0].invoice_count == 1


@pytest.mark.asyncio
async def test_rows_reconcile_with_the_counted_lines() -> None:
    ohio = _jurisdiction("OH", 725, "Ohio")
    california = _jurisdiction("CA", 875, "California")
    invoice_a = _invoice()
    invoice_b = _invoice()
    exempt = _line(
        invoice_b, net=2500, vat_amount=0, vat_rate_bp=0, vat_rate="exempt"
    )

    result = await _sales_return(
        [
            (invoice_a, _line(invoice_a, net=10000, vat_amount=725, jurisdiction=ohio), ohio),
            (
                invoice_b,
                _line(invoice_b, net=20000, vat_amount=1750, jurisdiction=california),
                california,
            ),
            (invoice_b, exempt, None),
        ],
        [(_registration(ohio), ohio), (_registration(california), california)],
        [],
    )

    assert sum(r.taxable_net for r in result.rows) == 10000 + 20000 + 2500
    assert sum(r.tax_collected for r in result.rows) == 725 + 1750
    assert result.total_tax_collected == 2475
    assert result.total_taxable_net == 32500


# ---------------------------------------------------------------------------
# D — the VAT summary reads output by rate and input from 2220
# ---------------------------------------------------------------------------


def _gb_entity() -> SimpleNamespace:
    return SimpleNamespace(
        id=ENTITY_ID, name="Widgets Ltd", tax_system="vat", currency="GBP"
    )


@pytest.mark.asyncio
async def test_vat_summary_groups_output_by_rate_and_nets_input() -> None:
    invoice = _invoice(total=24000)
    standard = _line(
        invoice, net=10000, vat_amount=2000, vat_rate_bp=2000, vat_rate="20%"
    )
    zero = _line(invoice, net=5000, vat_amount=0, vat_rate_bp=0, vat_rate="0%")
    db = _Session(
        _Result([(invoice, standard, None), (invoice, zero, None)]),
        _Result([]),
        _Result([]),
        _Result([3500]),
    )

    result = await TaxReturnService.vat_summary(
        db, entity=_gb_entity(), period_start=PERIOD_START, period_end=PERIOD_END
    )

    assert [(r.rate_bp, r.net, r.tax, r.invoice_count) for r in result.output_rows] == [
        (0, 5000, 0, 1),
        (2000, 10000, 2000, 1),
    ]
    assert result.total_output_tax == 2000
    assert result.total_input_tax == 3500
    assert result.net_payable == -1500  # a repayment position, stated
    # The input-tax query is scoped three ways: the entity on the transaction
    # AND on the account, the period's dates, and BOTH in-scope statuses —
    # `posted` alone would drop a reversed original and keep its
    # compensating entry (input tax −X instead of 0).
    input_sql, input_params = db.statements[3], db.params[3]
    assert "accounts.code" in input_sql
    assert "transactions.entity_id" in input_sql
    assert "accounts.entity_id" in input_sql
    assert "transactions.effective_date >=" in input_sql
    assert "transactions.status IN " in input_sql
    # The expanding IN parameter carries the whole status list, not one value.
    assert [v for v in input_params.values() if isinstance(v, list)] == [
        ["posted", "reversed"]
    ]
    # Bound TWICE: the transaction's entity and the account's entity.
    assert list(input_params.values()).count(ENTITY_ID) == 2


@pytest.mark.asyncio
async def test_a_reversed_purchase_pair_nets_to_zero_not_minus_x() -> None:
    """F3: ``reversed`` is in scope, so the compensating pair nets to zero.

    Real SQL, real SUM. The original purchase's 2220 debit is ``reversed``
    and the reversal's compensating credit is ``posted``; filtering to
    ``posted`` alone keeps the compensation and drops the original, so input
    tax reads −2000 instead of 0.
    """
    async with _sqlite_ledger() as db:
        total = await TaxReturnService._input_tax(
            db, ENTITY_ID, PERIOD_START, PERIOD_END
        )
        assert total == 0

        # The same pair with the original MISSING is what the old filter did.
        await db.execute(
            text("UPDATE transactions SET status = 'void' WHERE status = 'reversed'")
        )
        await db.commit()
        assert (
            await TaxReturnService._input_tax(db, ENTITY_ID, PERIOD_START, PERIOD_END)
            == -2000
        )


#: Only the columns the input-tax query reads — the mapped models are
#: PostgreSQL-native and ``create_all`` will not compile on SQLite.
_SQLITE_LEDGER_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS accounts (
        id CHAR(36) PRIMARY KEY NOT NULL,
        code VARCHAR(10) NOT NULL UNIQUE,
        name VARCHAR(255) NOT NULL,
        category VARCHAR(20) NOT NULL,
        type VARCHAR(30) NOT NULL,
        parent_id CHAR(36),
        entity_id CHAR(36),
        vat_rate VARCHAR(10),
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transactions (
        created_by CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        reference VARCHAR(14) UNIQUE,
        description TEXT,
        contact_id CHAR(36),
        entity_id CHAR(36),
        total_amount INTEGER,
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        exchange_rate_e8 BIGINT,
        base_currency VARCHAR(3),
        mirror_hub_account_code VARCHAR(10),
        status VARCHAR(10) NOT NULL DEFAULT 'draft',
        effective_date DATE,
        recorded_at DATETIME,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS postings (
        created_by CHAR(36),
        entity_id CHAR(36),
        id CHAR(36) PRIMARY KEY NOT NULL,
        transaction_id CHAR(36) NOT NULL,
        account_id CHAR(36) NOT NULL,
        debit_amount INTEGER NOT NULL DEFAULT 0,
        credit_amount INTEGER NOT NULL DEFAULT 0,
        description TEXT,
        asset VARCHAR(20),
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


@asynccontextmanager
async def _sqlite_ledger():
    """One entity's 2220, one reversed purchase's pair, as real rows."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        for ddl in _SQLITE_LEDGER_SCHEMA:
            await conn.execute(text(ddl))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        account = Account(
            id=uuid.uuid4(),
            code="2220",
            name="VAT Input",
            category="Liability",
            type="CurrentLiability",
            entity_id=ENTITY_ID,
        )
        db.add(account)
        await db.flush()
        # (status, debit, credit): the original is `reversed`, its
        # compensation is `posted` — the state a reversal really leaves.
        for status, debit, credit in (
            ("reversed", 2000, 0),
            ("posted", 0, 2000),
        ):
            transaction_id = uuid.uuid4()
            await db.execute(
                text(
                    "INSERT INTO transactions (id, entity_id, status, "
                    "effective_date, total_amount, currency, description) "
                    "VALUES (:id, :eid, :status, :day, 0, 'GBP', 'purchase')"
                ),
                {
                    "id": transaction_id.hex,
                    "eid": ENTITY_ID.hex,
                    "status": status,
                    "day": date(2026, 11, 5),
                },
            )
            await db.execute(
                text(
                    "INSERT INTO postings (id, transaction_id, account_id, "
                    "debit_amount, credit_amount) "
                    "VALUES (:id, :tid, :aid, :d, :c)"
                ),
                {
                    "id": uuid.uuid4().hex,
                    "tid": transaction_id.hex,
                    "aid": account.id.hex,
                    "d": debit,
                    "c": credit,
                },
            )
        await db.commit()
        yield db
    await engine.dispose()


@pytest.mark.asyncio
async def test_vat_summary_parses_a_label_when_basis_points_are_missing() -> None:
    invoice = _invoice(total=10825)
    line = _line(
        invoice,
        net=10000,
        vat_amount=825,
        vat_rate_bp=None,
        vat_rate="8.25%",
    )
    db = _Session(_Result([(invoice, line, None)]), _Result([]), _Result([]), _Result([0]))

    result = await TaxReturnService.vat_summary(
        db, entity=_gb_entity(), period_start=PERIOD_START, period_end=PERIOD_END
    )

    assert result.output_rows[0].rate_bp == 825
    assert result.output_rows[0].tax == 825


@pytest.mark.asyncio
async def test_vat_summary_refuses_a_line_with_no_rate_and_no_label() -> None:
    from src.services.tax_return_service import TaxReturnServiceError

    invoice = _invoice()
    line = _line(invoice, vat_amount=0, vat_rate_bp=None, vat_rate="")
    db = _Session(_Result([(invoice, line, None)]), _Result([]), _Result([]))

    with pytest.raises(TaxReturnServiceError) as caught:
        await TaxReturnService.vat_summary(
            db, entity=_gb_entity(), period_start=PERIOD_START, period_end=PERIOD_END
        )
    assert caught.value.status_code == 422
    assert str(line.id) in caught.value.message


@pytest.mark.asyncio
async def test_vat_summary_nets_a_credit_note_against_its_rate() -> None:
    invoice = _invoice(total=12000)
    line = _line(
        invoice, net=10000, vat_amount=2000, vat_rate_bp=2000, vat_rate="20%"
    )
    note = _credit_note(invoice, -12000)
    db = _Session(
        _Result([(invoice, line, None)]),
        _Result([(note, invoice, line, None)]),
        _Result([(invoice.id,)]),
        _Result([0]),
    )

    result = await TaxReturnService.vat_summary(
        db, entity=_gb_entity(), period_start=PERIOD_START, period_end=PERIOD_END
    )

    assert result.output_rows[0].tax == 0
