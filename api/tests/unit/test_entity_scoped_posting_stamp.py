"""Every Posting row carries its transaction's entity — three paths.

The defect this file closes: a ``postings`` row written NULL-scoped is
invisible to every entity-scoped read of the transaction that owns it.  The
tenancy loader (``ENTITY_SCOPE_MODE=log``, the production default) injects
``entity_id == <scope>`` into ORM reads, including ``selectinload`` of a
transaction's postings.  The symptoms differ by path:

* ``reverse_transaction`` returned a reversal whose postings list was empty,
  and a scoped ledger showed the original without its compensation.
* the recurring journal vanished from the entity's GL entirely.
* a tax-remittance draft could not be posted under the same bound scope:
  ``post_transaction`` saw zero legs and refused as unbalanced.

Each test runs against a real in-memory SQLite schema, with a REAL entity
scope bound through ``entity_scope`` and the scope mode pinned to ``log`` —
never ``off``.  Only the tax return's read-only report is stubbed; every
write and every posting examined here is a real row.
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack, asynccontextmanager
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from src.models.account import Account
from src.models.bank_account import BankAccount
from src.models.entity import Entity
from src.models.transaction import Posting, Transaction
from src.services.recurring_service import RecurringService
from src.services.tax_return_service import TaxReturnService
from src.services.transaction_service import TransactionService
from src.tenancy.scope_enforcement import (
    current_entity_scope,
    entity_scope,
    scope_mode,
)
from src.validators.tax_return import (
    SalesTaxReturnResponse,
    SalesTaxReturnRow,
)
from tests.unit.inventory_receipt_support import (
    ACCOUNTING_TABLES,
    DEFAULT_CHART,
    seed_accounts,
)

ENTITY_ID = uuid.uuid4()
TODAY = date.today()
PERIOD_START = date(2026, 10, 1)
PERIOD_END = date(2026, 12, 31)

#: The chart every world seeds: the shared default plus the two codes the
#: sales-tax remittance resolves (its liability 2200 and the chart's bank 1000).
CHART = {
    **DEFAULT_CHART,
    "1000": ("Bank", "Asset", "Bank"),
    "2200": ("Sales Tax Payable", "Liability", "CurrentLiability"),
}

_ENTITY_DDL = """
CREATE TABLE IF NOT EXISTS entities (
    id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
    name VARCHAR(255) NOT NULL UNIQUE,
    legal_type VARCHAR(30) NOT NULL DEFAULT 'limited_company',
    framework VARCHAR(20) NOT NULL DEFAULT 'uk-gaap',
    fiscal_year_start VARCHAR(5) NOT NULL DEFAULT '04-06',
    vat_registered BOOLEAN NOT NULL DEFAULT 0,
    vat_number VARCHAR(20), vat_scheme VARCHAR(10),
    address_line1 VARCHAR(255), address_line2 VARCHAR(255),
    city VARCHAR(100), postcode VARCHAR(20),
    country VARCHAR(100) NOT NULL DEFAULT 'United Kingdom',
    company_number VARCHAR(20), email VARCHAR(255), phone VARCHAR(50),
    currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
    jurisdiction CHAR(2) NOT NULL DEFAULT 'GB',
    tax_system VARCHAR(16) NOT NULL DEFAULT 'vat',
    accounting_basis VARCHAR(8) NOT NULL DEFAULT 'accrual',
    ledger_name VARCHAR(64) NOT NULL UNIQUE,
    setup_state VARCHAR(16) NOT NULL DEFAULT 'none',
    created_by CHAR(36) NOT NULL,
    is_active BOOLEAN NOT NULL DEFAULT 1,
    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

#: Both bank tables exist because ``BankAccount.transactions`` is
#: ``lazy="selectin"`` — merely loading an account reads its rows.
_BANK_DDL = [
    """
    CREATE TABLE IF NOT EXISTS bank_accounts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        name VARCHAR(255) NOT NULL,
        sort_code VARCHAR(10), account_number VARCHAR(20), iban VARCHAR(34),
        currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        opening_balance INTEGER NOT NULL DEFAULT 0,
        current_balance INTEGER NOT NULL DEFAULT 0,
        is_active BOOLEAN NOT NULL DEFAULT 1,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_transactions (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36),
        bank_account_id CHAR(36) NOT NULL,
        date DATE NOT NULL,
        description TEXT NOT NULL,
        amount INTEGER NOT NULL,
        reference VARCHAR(255), type VARCHAR(50), fitid VARCHAR(255),
        import_hash VARCHAR(64),
        status VARCHAR(20) NOT NULL DEFAULT 'imported',
        matched_transaction_id CHAR(36), contact_id CHAR(36),
        category VARCHAR(100),
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
]


def _assert_bound_production_scope() -> None:
    """The scope is real and the mode is ``log`` — never a disabled switch."""
    assert scope_mode() == "log"
    assert current_entity_scope.get() == ENTITY_ID


@asynccontextmanager
async def _world(*, tax_system: str = "vat", bind_scope: bool = True):
    """An entity with a chart and one bank account, under a bound scope."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        await conn.execute(text(_ENTITY_DDL))
        for ddl in [*ACCOUNTING_TABLES, *_BANK_DDL]:
            await conn.execute(text(ddl))

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        with ExitStack() as stack:
            if bind_scope:
                stack.enter_context(entity_scope(ENTITY_ID))
                _assert_bound_production_scope()
            else:
                assert current_entity_scope.get() is None
            db.add(
                Entity(
                    id=ENTITY_ID,
                    name="Widgets Ltd",
                    ledger_name=f"entity-{ENTITY_ID.hex[:8]}",
                    currency="GBP",
                    jurisdiction="GB",
                    tax_system=tax_system,
                    created_by=uuid.uuid4(),
                )
            )
            await seed_accounts(db, ENTITY_ID, chart=CHART)
            db.add(
                BankAccount(
                    id=uuid.uuid4(),
                    entity_id=ENTITY_ID,
                    name="Current",
                    currency="GBP",
                    opening_balance=0,
                    current_balance=0,
                    is_active=True,
                )
            )
            await db.commit()
            yield db

    await engine.dispose()


async def _accounts(db: AsyncSession) -> dict[str, Account]:
    rows = (
        (
            await db.execute(
                select(Account).where(Account.entity_id == ENTITY_ID)
            )
        )
        .scalars()
        .all()
    )
    return {row.code: row for row in rows}


async def _postings_for(db: AsyncSession, transaction_id: uuid.UUID) -> list[Posting]:
    """A scoped read: the loader adds ``entity_id == scope`` to this query."""
    rows = (
        (
            await db.execute(
                select(Posting).where(Posting.transaction_id == transaction_id)
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def _posted_transaction(
    db: AsyncSession,
    *,
    entity_id: uuid.UUID | None,
    debit_account: Account,
    credit_account: Account,
    amount: int,
    description: str,
) -> Transaction:
    """A real posted journal: two legs, each stamped with its own entity."""
    transaction = Transaction(
        entity_id=entity_id,
        description=description,
        currency="GBP",
        status="posted",
        effective_date=TODAY,
        total_amount=amount,
        recorded_at=datetime.now(timezone.utc),
    )
    db.add(transaction)
    await db.flush()
    db.add(
        Posting(
            transaction_id=transaction.id,
            entity_id=entity_id,
            account_id=debit_account.id,
            debit_amount=amount,
            credit_amount=0,
            description=description,
        )
    )
    db.add(
        Posting(
            transaction_id=transaction.id,
            entity_id=entity_id,
            account_id=credit_account.id,
            debit_amount=0,
            credit_amount=amount,
            description=description,
        )
    )
    await db.commit()
    return transaction


@pytest.mark.asyncio
async def test_reversal_postings_are_stamped_and_visible_in_scope(monkeypatch) -> None:
    """POST /transactions/{id}/reverse returns a reversal with two legs.

    Under the bound scope a NULL-scoped reversal posting is filtered out:
    ``reverse_transaction`` returned an empty postings list and a scoped
    ledger showed the original without its compensation.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    monkeypatch.delenv("FORNANCE_LEDGER_URL", raising=False)
    async with _world() as db:
        accounts = await _accounts(db)
        original = await _posted_transaction(
            db,
            entity_id=ENTITY_ID,
            debit_account=accounts["1010"],
            credit_account=accounts["4000"],
            amount=5000,
            description="Receipt to reverse",
        )

        reversal = await TransactionService.reverse_transaction(
            db, original.id, entity_id=ENTITY_ID
        )

        assert reversal.entity_id == ENTITY_ID
        # The RETURNED reversal must carry its legs, not just the rows.
        assert len(reversal.postings) == 2
        scoped = await _postings_for(db, reversal.id)
        assert len(scoped) == 2
        assert {posting.entity_id for posting in scoped} == {ENTITY_ID}

        # The compensation is the original with its sides swapped.
        assert {
            (posting.account_id, posting.debit_amount, posting.credit_amount)
            for posting in scoped
        } == {
            (accounts["1010"].id, 0, 5000),
            (accounts["4000"].id, 5000, 0),
        }
        assert original.status == "reversed"


@pytest.mark.asyncio
async def test_reversal_of_a_global_transaction_does_not_invent_an_entity(
    monkeypatch,
) -> None:
    """A NULL-scoped transaction reverses to NULL-scoped postings.

    The stamp comes from the TRANSACTION, not from any request context: a
    legacy global row must stay global.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    monkeypatch.delenv("FORNANCE_LEDGER_URL", raising=False)
    async with _world(bind_scope=False) as db:
        accounts = await _accounts(db)
        original = await _posted_transaction(
            db,
            entity_id=None,
            debit_account=accounts["1010"],
            credit_account=accounts["4000"],
            amount=5000,
            description="Legacy global receipt",
        )

        reversal = await TransactionService.reverse_transaction(db, original.id)

        assert reversal.entity_id is None
        assert len(reversal.postings) == 2
        assert {posting.entity_id for posting in reversal.postings} == {None}


@pytest.mark.asyncio
async def test_recurring_journal_appears_in_the_entity_ledger(monkeypatch) -> None:
    """The recurring template's posted journal is in the entity's ledger.

    Its transaction was entity-stamped but its legs were not: every scoped GL
    read filtered the journal out, leaving a posted entry that no report saw.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    monkeypatch.delenv("FORNANCE_LEDGER_URL", raising=False)
    async with _world() as db:
        accounts = await _accounts(db)
        template = SimpleNamespace(next_run_date=TODAY)
        recurring = SimpleNamespace(
            description="Monthly rent",
            contact_id=None,
            debit_account_id=accounts["5000"].id,
            credit_account_id=accounts["1010"].id,
            amount_pence=12500,
        )

        await RecurringService._create_transaction_from_template(
            db, template, recurring
        )
        await db.commit()

        items, total = await TransactionService.list_transactions(
            db, entity_id=ENTITY_ID
        )
        assert total == 1
        journal = items[0]
        assert journal.entity_id == ENTITY_ID
        assert journal.status == "posted"
        assert len(journal.postings) == 2
        assert {posting.entity_id for posting in journal.postings} == {ENTITY_ID}
        assert sum(posting.debit_amount for posting in journal.postings) == 12500

        scoped = await _postings_for(db, journal.id)
        assert len(scoped) == 2


def _sales_return(total: int = 7250) -> SalesTaxReturnResponse:
    return SalesTaxReturnResponse(
        entity_id=ENTITY_ID,
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        rows=[
            SalesTaxReturnRow(
                tax_jurisdiction_id=uuid.uuid4(),
                country="US",
                state="OH",
                label="Ohio",
                rate_bp=725,
                taxable_net=100000,
                tax_collected=total,
                invoice_count=1,
                credit_note_count=0,
            )
        ],
        total_tax_collected=total,
        total_taxable_net=100000,
    )


@pytest.mark.asyncio
async def test_tax_remittance_draft_posts_under_the_same_bound_scope(
    monkeypatch,
) -> None:
    """The remittance draft's legs are visible, so the draft can be posted.

    With NULL-scoped legs, ``post_transaction`` loads the draft with zero
    postings and refuses as unbalanced — the remittance could never be posted
    through the API under the entity that owns it.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    monkeypatch.delenv("FORNANCE_LEDGER_URL", raising=False)
    # The report is a stock take of invoices; this file is about the draft
    # it produces and the ability to post it, so only that read is stubbed.
    monkeypatch.setattr(
        TaxReturnService,
        "sales_tax_return",
        AsyncMock(return_value=_sales_return()),
    )
    async with _world(tax_system="sales_tax") as db:
        entity = await db.get(Entity, ENTITY_ID)
        assert entity is not None

        response = await TaxReturnService.create_remittance(
            db,
            entity=entity,
            period_start=PERIOD_START,
            period_end=PERIOD_END,
        )

        scoped = await _postings_for(db, response.transaction_id)
        assert len(scoped) == 2
        assert {posting.entity_id for posting in scoped} == {ENTITY_ID}

        posted = await TransactionService.post_transaction(
            db, response.transaction_id, entity_id=ENTITY_ID
        )
        assert posted.status == "posted"
        assert len(posted.postings) == 2
