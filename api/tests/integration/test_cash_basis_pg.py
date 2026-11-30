"""F64-1 — the settlement view against a REAL Postgres (Contract F64-1 D3).

Skipped unless ``CASH_BASIS_TEST_DATABASE_URL`` names a scratch database. The
run drops and recreates the schema in THAT database, so it must never point at
the live one. On thebrick:

    docker exec accounting-postgres createdb -U accounting scratch_f641
    CASH_BASIS_TEST_DATABASE_URL=postgresql+asyncpg://accounting:<pw>@127.0.0.1:5432/scratch_f641 \
        .venv/bin/pytest tests/integration/test_cash_basis_pg.py -q

The engine's SQL is the part unit tests cannot reach: entity scoping, the
``coalesce(effective_date, date(recorded_at))`` window, the invoice join and the
contact-name load.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

URL = os.environ.get("CASH_BASIS_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="CASH_BASIS_TEST_DATABASE_URL is not set (needs a scratch Postgres)",
)

NOW = datetime(2026, 11, 29, 12, 0, 0, tzinfo=timezone.utc)


_TABLES = (
    "fx_revaluations",
    "invoice_settlements",
    "postings",
    "invoices",
    "transactions",
    "accounts",
    "contacts",
    "entities",
    "users",
)


@pytest_asyncio.fixture
async def db():
    """A session on the scratch database, with the rows this file writes removed.

    The database is expected to be a **schema-only clone of the live schema**
    (``pg_dump -s``), so the proof runs against exactly what is deployed. The
    guard refuses a database that already holds entities unless the caller
    opts in — this fixture deletes rows, so it must never meet real data.
    """
    engine = create_async_engine(URL, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        existing = await session.scalar(text("select count(*) from entities"))
        if existing and os.environ.get("CASH_BASIS_ALLOW_NONEMPTY") != "1":
            raise RuntimeError(
                "refusing to run against a database that holds entities: point "
                "CASH_BASIS_TEST_DATABASE_URL at a schema-only scratch clone"
            )
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
        yield session
        for table in _TABLES:
            await session.execute(text(f"delete from {table}"))
        await session.commit()
    await engine.dispose()


async def _seed(db):
    from src.models.account import Account
    from src.models.contact import Contact
    from src.models.entity import Entity
    from src.models.invoice import Invoice
    from src.models.transaction import Posting, Transaction
    from src.models.user import User

    user = User(
        id=uuid.uuid4(),
        email="owner@example.com",
        hashed_password="x",
        display_name="Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name="Cash Retail Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="cash",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=user.id,
        is_active=True,
    )
    db.add(entity)
    await db.flush()

    def account(code, name, category, type_):
        row = Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code=code,
            name=name,
            category=category,
            type=type_,
            is_active=True,
        )
        db.add(row)
        return row

    bank = account("1010", "Bank Current Account", "Asset", "Bank")
    ar = account("1100", "Trade Debtors", "Asset", "CurrentAsset")
    vat = account("2210", "Output VAT", "Liability", "CurrentLiability")
    revenue = account("4000", "Sales", "Revenue", "Revenue")

    contact = Contact(
        id=uuid.uuid4(),
        type="customer",
        name="Acme Widgets",
        email="ap@acme.example",
        country="GB",
        currency="GBP",
    )
    db.add(contact)
    await db.flush()

    def txn(day, postings):
        row = Transaction(
            id=uuid.uuid4(),
            entity_id=entity.id,
            contact_id=contact.id,
            reference=f"JE-{uuid.uuid4().hex[:6]}",
            description="cash-basis fixture",
            status="posted",
            effective_date=day,
            created_at=NOW,
            updated_at=NOW,
        )
        db.add(row)
        for acc, debit, credit in postings:
            db.add(
                Posting(
                    id=uuid.uuid4(),
                    transaction_id=row.id,
                    account_id=acc.id,
                    debit_amount=debit,
                    credit_amount=credit,
                    created_at=NOW,
                )
            )
        return row

    invoice_txn = txn(
        date(2026, 1, 5),
        [(ar, 1200, 0), (revenue, 0, 1000), (vat, 0, 200)],
    )
    receipt = txn(
        date(2026, 2, 10),
        [(bank, 1200, 0), (ar, 0, 1200)],
    )
    invoice = Invoice(
        id=uuid.uuid4(),
        reference="INV-2026-0001",
        contact_id=contact.id,
        transaction_id=invoice_txn.id,
        entity_id=entity.id,
        status="paid",
        issue_date=date(2026, 1, 5),
        due_date=date(2026, 2, 4),
        subtotal=1000,
        vat_total=200,
        total=1200,
        currency="GBP",
        paid_at=datetime(2026, 2, 10, 9, tzinfo=timezone.utc),
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(invoice)
    await db.flush()
    return entity, invoice, receipt


@pytest.mark.asyncio
async def test_the_engine_reads_a_real_postgres_and_recognises_the_net(db) -> None:
    from src.services.cash_basis import CashBasisService

    entity, invoice, _ = await _seed(db)

    result = await CashBasisService.recognise(db, entity, date(2026, 3, 31))

    revenue = sum(
        r.amount for r in result.recognitions if r.account.category == "Revenue"
    )
    assert revenue == 1000  # the line net, never the 1200 receipt
    assert [r.date for r in result.recognitions] == [date(2026, 2, 10)]
    assert result.complete is True
    # The invoice was matched to its own row, so the declaration adds nothing.
    assert all(r.source == "receipt" for r in result.recognitions)


@pytest.mark.asyncio
async def test_the_cash_pl_runs_through_the_service_on_a_real_postgres(db) -> None:
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, _, _ = await _seed(db)
    request = ReportRunRequest(
        template_name="profit_and_loss",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 3, 31),
        entity_id=entity.id,
    )

    report = await ReportService.run_pl(db, request, entity_id=entity.id)

    assert report.basis == "cash"
    assert report.revenue.subtotal == 1000
    assert report.net_profit == 1000
    disclosure = report.cash_basis
    assert disclosure is not None
    assert disclosure.accrual.revenue == 1000
    assert disclosure.cash.revenue == 1000
    assert disclosure.adjustment.revenue == 0
    assert len(disclosure.settlements) == 1
    assert disclosure.settlements[0].settled_by == "receipt"


@pytest.mark.asyncio
async def test_the_balance_sheet_still_refuses_on_a_real_postgres(db) -> None:
    from src.services.report_service import (
        CashBasisReportUnavailableError,
        ReportService,
    )
    from src.validators.report import ReportRunRequest

    entity, _, _ = await _seed(db)
    request = ReportRunRequest(
        template_name="balance_sheet",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 3, 31),
        entity_id=entity.id,
    )

    with pytest.raises(CashBasisReportUnavailableError) as raised:
        await ReportService.run_bs(db, request, entity_id=entity.id)

    assert raised.value.code == "cash_basis_reports_unavailable"
    assert "settlement view" in raised.value.message


@pytest.mark.asyncio
async def test_the_rest_route_returns_the_cash_pl_on_a_real_postgres(db) -> None:
    """The contract's live probe: POST /api/v1/reports/run, cash, through HTTP."""
    from httpx import ASGITransport, AsyncClient

    from src.config.database import get_db
    from src.index import app

    entity, _, _ = await _seed(db)
    app.dependency_overrides[get_db] = lambda: db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/v1/reports/run",
                json={
                    "template_name": "profit_and_loss",
                    "start_date": "2026-01-01",
                    "end_date": "2026-03-31",
                    "entity_id": str(entity.id),
                },
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200, response.text
    report = response.json()["report"]
    assert report["basis"] == "cash"
    assert report["cash_basis"]["method"] == "settlement"
    assert report["cash_basis"]["cash"]["revenue"] == 1000
    assert report["cash_basis"]["accrual"]["revenue"] == 1000


# ---------------------------------------------------------------------------
# The rest of contract D3, against the deployed schema
# ---------------------------------------------------------------------------


async def _add_accounts(db, entity, rows):
    from src.models.account import Account

    made = {}
    for code, name, category, type_ in rows:
        row = Account(
            id=uuid.uuid4(),
            entity_id=entity.id,
            code=code,
            name=name,
            category=category,
            type=type_,
            is_active=True,
        )
        db.add(row)
        made[code] = row
    await db.flush()
    return made


async def _add_txn(db, entity, contact, day, postings):
    from src.models.transaction import Posting, Transaction

    row = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        contact_id=contact.id,
        reference=f"JE-{uuid.uuid4().hex[:6]}",
        description="cash-basis fixture",
        status="posted",
        effective_date=day,
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(row)
    await db.flush()
    for acc, debit, credit in postings:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=row.id,
                account_id=acc.id,
                debit_amount=debit,
                credit_amount=credit,
                created_at=NOW,
            )
        )
    await db.flush()
    return row


async def _pl(db, entity, start=date(2026, 1, 1), end=date(2026, 12, 31)):
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    request = ReportRunRequest(
        template_name="profit_and_loss",
        start_date=start,
        end_date=end,
        entity_id=entity.id,
    )
    return await ReportService.run_pl(db, request, entity_id=entity.id)


@pytest.mark.asyncio
async def test_a_bill_and_payment_recognise_the_expense_net(db) -> None:
    entity, _, _ = await _seed(db)
    from src.models.contact import Contact
    from sqlalchemy import select

    contact = (await db.execute(select(Contact))).scalars().first()
    accounts = await _add_accounts(
        db,
        entity,
        [
            ("2220", "Input VAT", "Liability", "CurrentLiability"),
            ("2000", "Trade Creditors", "Liability", "CurrentLiability"),
            ("5000", "Office Costs", "Expense", "Expense"),
        ],
    )
    await _add_txn(
        db, entity, contact, date(2026, 1, 10),
        [
            (accounts["5000"], 500, 0),
            (accounts["2220"], 100, 0),
            (accounts["2000"], 0, 600),
        ],
    )
    from src.models.account import Account

    bank = (
        await db.execute(
            select(Account).where(
                Account.entity_id == entity.id, Account.code == "1010"
            )
        )
    ).scalars().first()
    await _add_txn(
        db, entity, contact, date(2026, 2, 10),
        [(accounts["2000"], 600, 0), (bank, 0, 600)],
    )

    report = await _pl(db, entity)

    assert report.cash_basis is not None
    assert report.cash_basis.cash.expenses == 500
    assert report.cash_basis.accrual.expenses == 500


@pytest.mark.asyncio
async def test_a_foreign_currency_row_is_excluded_and_marks_it_incomplete(db) -> None:
    entity, _, _ = await _seed(db)
    from src.models.transaction import Transaction

    usd = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        reference="JE-USD",
        description="usd fixture",
        status="posted",
        effective_date=date(2026, 2, 1),
        currency="USD",
        created_at=NOW,
        updated_at=NOW,
    )
    db.add(usd)
    await db.flush()

    report = await _pl(db, entity)

    disclosure = report.cash_basis
    assert disclosure is not None
    assert disclosure.complete is False
    assert [(row.currency, row.kind) for row in disclosure.fx_excluded] == [
        ("USD", "transaction")
    ]
    # The GBP invoice is still recognised; the USD row is not converted.
    assert disclosure.cash.revenue == 1000


@pytest.mark.asyncio
async def test_the_bridge_accrual_equals_the_accrual_report(db) -> None:
    entity, _, _ = await _seed(db)

    cash_report = await _pl(db, entity)
    entity.accounting_basis = "accrual"
    await db.flush()
    accrual_report = await _pl(db, entity)

    bridge = cash_report.cash_basis.accrual
    assert bridge.revenue == accrual_report.revenue.subtotal
    assert bridge.direct_costs == accrual_report.direct_costs.subtotal
    assert bridge.expenses == accrual_report.expenses.subtotal
    assert bridge.net_profit == accrual_report.net_profit


@pytest.mark.asyncio
async def test_the_cash_trial_balance_still_runs(db) -> None:
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, _, _ = await _seed(db)
    request = ReportRunRequest(
        template_name="trial_balance",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        entity_id=entity.id,
    )

    report = await ReportService.run_tb(db, request, entity_id=entity.id)

    assert report.basis == "cash"
    assert report.balanced is True
