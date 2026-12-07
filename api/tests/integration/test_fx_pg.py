"""F64-3a — the base ledger against a REAL Postgres (Contract F64-3 C3).

Skipped unless ``CASH_BASIS_TEST_DATABASE_URL`` names a scratch database (a
schema-only clone of the live schema; migration 041 must be applied). The
fixture wipes the rows it owns, so it refuses a database that already holds
entities unless ``CASH_BASIS_ALLOW_NONEMPTY=1``.

Proof: a GBP entity issues a EUR invoice at £0.85/€; approving it drafts a
journal whose postings are BASE and balance exactly; the invoice's own totals
stay EUR; the trial balance balances; the e-invoice still says EUR; and the
cash-basis view recognises the settled invoice instead of excluding it.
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

NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=timezone.utc)

_TABLES = (
    "bill_fx_revaluations",
    "bill_settlements",
    "fx_revaluations",
    "invoice_settlements",
    "postings",
    "invoice_lines",
    "invoices",
    "transactions",
    "accounts",
    "contacts",
    "entities",
    "users",
)


@pytest_asyncio.fixture
async def db():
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
        name="Blue Harbour Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        vat_number="GB123456789",
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="cash",
        address_line1="1 Harbour Road",
        city="Bristol",
        postcode="BS1 4AA",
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
    account("2210", "Output VAT", "Liability", "CurrentLiability")
    account("4000", "Sales", "Revenue", "Revenue")

    contact = Contact(
        id=uuid.uuid4(),
        entity_id=entity.id,
        type="customer",
        name="Acme Widgets",
        email="ap@acme.example",
        country="GB",
        currency="GBP",
    )
    db.add(contact)
    await db.commit()
    return entity, contact, bank, ar


async def _issue_eur_invoice(db, entity, contact):
    from src.services.invoice_service import InvoiceService
    from src.validators.invoice import InvoiceCreate, InvoiceLineCreate

    invoice = await InvoiceService.create_invoice(
        db,
        InvoiceCreate(
            contact_id=contact.id,
            entity_id=entity.id,
            issue_date=date(2026, 1, 5),
            due_date=date(2026, 2, 4),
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
    return invoice


@pytest.mark.asyncio
async def test_a_foreign_invoice_posts_base_and_keeps_its_own_amounts(db) -> None:
    from src.models.account import Account
    from src.models.invoice import Invoice
    from src.services.invoice_service import InvoiceService
    from src.services.transaction_service import TransactionService

    entity, contact, _, _ = await _seed(db)
    created = await _issue_eur_invoice(db, entity, contact)
    assert created.currency == "EUR"
    assert (created.subtotal, created.vat_total, created.total) == (1000, 200, 1200)
    assert created.exchange_rate_e8 == 85_000_000

    invoice = await db.get(Invoice, created.id)
    txn = await InvoiceService.post_invoice_gl(db, invoice)

    stored = await db.get(type(txn), txn.id)
    postings = stored.postings
    debits = sum(p.debit_amount for p in postings)
    credits = sum(p.credit_amount for p in postings)
    assert debits == credits == 1020  # 1200 EUR × 0.85
    assert stored.currency == "EUR"
    assert stored.exchange_rate_e8 == 85_000_000
    assert stored.base_currency == "GBP"

    by_code = {}
    for posting in postings:
        account = await db.get(Account, posting.account_id)
        by_code[account.code] = posting.debit_amount - posting.credit_amount
    assert by_code["1100"] == 1020
    assert by_code["4000"] == -850
    assert by_code["2210"] == -170

    # The document still says what the customer will see.
    await db.refresh(invoice)
    assert invoice.currency == "EUR"
    assert (invoice.subtotal, invoice.vat_total, invoice.total) == (1000, 200, 1200)

    # Post it so the reports and the cash-basis engine read it.
    await TransactionService.post_transaction(db, stored.id)

    # Cancelling reverses through the same base builder: no rate refusal,
    # no second translation, and the reversal balances.
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from src.models.transaction import Transaction

    await InvoiceService.cancel_invoice(db, created.id)
    reversal = (
        await db.execute(
            select(Transaction).where(
                Transaction.description.like("Reversal of%")
            )
        )
    ).scalars().one()
    reversal_row = await db.get(
        Transaction,
        reversal.id,
        options=[selectinload(Transaction.postings)],
    )
    assert sum(p.debit_amount for p in reversal_row.postings) == 1020
    assert sum(p.debit_amount for p in reversal_row.postings) == sum(
        p.credit_amount for p in reversal_row.postings
    )


@pytest.mark.asyncio
async def test_the_trial_balance_balances_and_the_einvoice_stays_eur(db) -> None:
    from src.models.invoice import Invoice
    from src.services.e_invoice import EInvoiceService
    from src.services.invoice_service import InvoiceService
    from src.services.report_service import ReportService
    from src.validators.report import ReportRunRequest

    entity, contact, _, _ = await _seed(db)
    created = await _issue_eur_invoice(db, entity, contact)
    outcome = await InvoiceService.approve_invoice(db, created.id, None, system_reason="test")
    assert outcome["status"] == "posted"
    invoice = await db.get(Invoice, created.id)
    assert invoice.transaction_id is not None

    request = ReportRunRequest(
        template_name="trial_balance",
        start_date=date(2026, 1, 1),
        end_date=date(2026, 12, 31),
        entity_id=entity.id,
    )
    report = await ReportService.run_tb(db, request, entity_id=entity.id)
    assert report.balanced is True

    # The e-invoice maps an ISSUED invoice; issuing (send) renders the PDF,
    # which this machine cannot do, so mark it issued and prove the mapping.
    invoice.status = "sent"
    await db.commit()
    document = await EInvoiceService.assemble(db, created.id)
    assert document.currency == "EUR"
    assert document.grand_total == 1200  # 1200 euro cents == €12.00 (doc units)


@pytest.mark.asyncio
async def test_the_cash_basis_view_recognises_a_settled_foreign_invoice(db) -> None:
    from src.models.invoice import Invoice
    from src.services.cash_basis import CashBasisService
    from src.services.invoice_service import InvoiceService
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    entity, contact, bank, ar = await _seed(db)
    created = await _issue_eur_invoice(db, entity, contact)
    invoice = await db.get(Invoice, created.id)
    txn = await InvoiceService.post_invoice_gl(db, invoice)
    await TransactionService.post_transaction(db, txn.id)

    # The receipt is base (1020), matching the invoice's translated AR.
    receipt = await TransactionService.create_transaction(
        db,
        TransactionCreate(
            description="Receipt — INV-EUR",
            contact_id=contact.id,
            effective_date=date(2026, 2, 10),
            idempotency_key=uuid.uuid4(),
            postings=[
                PostingCreate(account_id=bank.id, debit_amount=1020),
                PostingCreate(account_id=ar.id, credit_amount=1020),
            ],
        ),
        entity_id=entity.id,
    )
    await TransactionService.post_transaction(db, receipt.id)

    result = await CashBasisService.recognise(db, entity, date(2026, 3, 31))

    assert result.fx_excluded == []
    assert result.complete is True
    revenue = sum(
        r.amount for r in result.recognitions if r.account.category == "Revenue"
    )
    assert revenue == 850  # the document's line net, translated; never 1020


@pytest.mark.asyncio
async def test_a_manual_reversal_keeps_the_rate_and_the_base_legs(db) -> None:
    """F64-3: the compensating entry inherits the rate, so the cash-basis
    view cancels the original instead of excluding the reversal."""
    from src.models.transaction import Transaction
    from src.services.cash_basis import CashBasisService
    from src.services.transaction_service import TransactionService
    from src.validators.transaction import PostingCreate, TransactionCreate

    entity, contact, bank, ar = await _seed(db)
    txn = await TransactionService.create_transaction(
        db,
        TransactionCreate(
            description="EUR movement",
            contact_id=contact.id,
            effective_date=date(2026, 1, 5),
            currency="EUR",
            exchange_rate="0.85",
            idempotency_key=uuid.uuid4(),
            postings=[
                PostingCreate(account_id=bank.id, debit_amount=1200),
                PostingCreate(account_id=ar.id, credit_amount=1200),
            ],
        ),
        entity_id=entity.id,
    )
    await TransactionService.post_transaction(db, txn.id)
    reversal = await TransactionService.reverse_transaction(db, txn.id)
    row = await db.get(Transaction, reversal.id)

    assert row.currency == "EUR"
    assert row.exchange_rate_e8 == 85_000_000
    assert row.base_currency == "GBP"
    assert row.total_amount == 1200  # the document total, not the base 1020

    result = await CashBasisService.recognise(db, entity, date(2026, 3, 31))
    assert result.fx_excluded == []  # neither the entry nor its reversal
