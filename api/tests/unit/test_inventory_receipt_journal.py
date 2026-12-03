"""Point 8 — a stock receipt IS the purchase document and posts the ledger.

The defect this closes: ``receive_stock`` moved quantity and weighted-average
cost and wrote a movement, but posted no journal. The first sale of received
stock then credited an Inventory account nothing had ever debited —
``receive 10 @ £10`` left GL 1200 at 0, and ``sell 3`` (COGS 3000) drove it to
-3000 while the shelf still said seven units worth 7000.

Every test runs against a real in-memory SQLite schema with real rows: the
properties are ledger facts (a posted journal exists, its legs hit the named
accounts, the shelf moved with it), which a mock could only pretend to have.
The invoice-approval harness's hand-written DDL is reused through
``inventory_receipt_support`` so the accounting tables cannot drift.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import event, func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.inventory import StockMovement
from src.models.transaction import Posting, Transaction
from src.services.inventory_service import (
    InventoryService,
    InventoryServiceError,
)
from src.services.transaction_service import (
    TransactionService,
    TransactionServiceError,
)
from src.tenancy.scope_enforcement import (
    current_entity_scope,
    entity_scope,
    scope_mode,
)
from src.validators.inventory import InventoryItemCreate
from src.validators.transaction import PostingCreate, TransactionCreate
from tests.unit.inventory_receipt_support import (
    ACCOUNTING_TABLES,
    BANK_ACCOUNT_CODE,
    seed_accounts,
)

ENTITY_ID = uuid.uuid4()
OTHER_ENTITY_ID = uuid.uuid4()
TODAY = date.today()


def _assert_production_scope() -> None:
    """This file runs under the production default, never a forced ``off``.

    The defect this file closes hid exactly here: under ``ENTITY_SCOPE_MODE=
    log`` the tenancy loader filters a transaction's postings to the request
    entity, and a NULL-scoped posting vanishes from its own journal. Forcing
    the mode off made the receipt look fine while a real request got a 422.
    """
    assert scope_mode() == "log"
    assert current_entity_scope.get() == ENTITY_ID


_SQLITE_SCHEMA = [
    """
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
    """,
    """
    CREATE TABLE IF NOT EXISTS contacts (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36), type VARCHAR(10) NOT NULL,
        name VARCHAR(255) NOT NULL, company VARCHAR(255), email VARCHAR(255),
        phone VARCHAR(50), address_line1 VARCHAR(255), address_line2 VARCHAR(255),
        city VARCHAR(100), postcode VARCHAR(10),
        country VARCHAR(2) NOT NULL DEFAULT 'GB',
        vat_number VARCHAR(20),
        payment_terms VARCHAR(50) NOT NULL DEFAULT 'Net 30',
        default_gl_account_id CHAR(36), currency VARCHAR(3) NOT NULL DEFAULT 'GBP',
        status VARCHAR(10) NOT NULL DEFAULT 'active',
        total_invoiced INTEGER NOT NULL DEFAULT 0,
        total_paid INTEGER NOT NULL DEFAULT 0,
        total_owing INTEGER NOT NULL DEFAULT 0,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    *ACCOUNTING_TABLES,
    """
    CREATE TABLE IF NOT EXISTS inventory_items (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36), sku VARCHAR(64) NOT NULL, name VARCHAR(255) NOT NULL,
        quantity_on_hand INTEGER NOT NULL DEFAULT 0,
        unit_cost_pence INTEGER NOT NULL DEFAULT 0,
        inventory_account_code VARCHAR(10) NOT NULL DEFAULT '1200',
        cogs_account_code VARCHAR(10) NOT NULL DEFAULT '5000',
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_by CHAR(36)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stock_movements (
        id CHAR(36) PRIMARY KEY NOT NULL DEFAULT (gen_random_uuid()),
        entity_id CHAR(36), item_id CHAR(36) NOT NULL,
        quantity_delta INTEGER NOT NULL,
        cost_pence INTEGER NOT NULL DEFAULT 0,
        movement_type VARCHAR(20) NOT NULL,
        transaction_id CHAR(36) UNIQUE,
        invoice_line_id CHAR(36), note TEXT,
        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
        created_by CHAR(36)
    )
    """,
]


async def _entity(db: AsyncSession, entity_id: uuid.UUID, name: str, tax_system: str) -> None:
    db.add(
        Entity(
            id=entity_id,
            name=name,
            ledger_name=f"entity-{entity_id.hex[:8]}",
            currency="GBP",
            jurisdiction="GB",
            tax_system=tax_system,
            created_by=uuid.uuid4(),
        )
    )
    await db.commit()


async def _supplier(db: AsyncSession, entity_id: uuid.UUID, name: str) -> uuid.UUID:
    contact = Contact(
        id=uuid.uuid4(), entity_id=entity_id, type="supplier", name=name
    )
    db.add(contact)
    await db.commit()
    return contact.id


@asynccontextmanager
async def _world(tax_system: str = "vat"):
    """An entity with a chart, two suppliers and an empty shelf."""
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _register_random_uuid(dbapi_conn, _record) -> None:
        dbapi_conn.create_function("gen_random_uuid", 0, lambda: uuid.uuid4().hex)

    async with engine.begin() as conn:
        for ddl in _SQLITE_SCHEMA:
            await conn.execute(text(ddl))
    factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as db:
        with entity_scope(ENTITY_ID):
            _assert_production_scope()
            await _entity(db, ENTITY_ID, "Widgets Ltd", tax_system)
            await _entity(db, OTHER_ENTITY_ID, "Other Ltd", "vat")
            await seed_accounts(db, ENTITY_ID)
            db.info["supplier_id"] = await _supplier(
                db, ENTITY_ID, "Acme Supplies"
            )
            db.info["foreign_supplier_id"] = await _supplier(
                db, OTHER_ENTITY_ID, "Elsewhere Supplies"
            )
            yield db
    await engine.dispose()


async def _item(db: AsyncSession, *, inventory_code: str = "1200"):
    return await InventoryService.create_item(
        db,
        InventoryItemCreate(
            sku=f"W-{uuid.uuid4().hex[:6]}",
            name="Widget",
            inventory_account_code=inventory_code,
        ),
    )


async def _legs(db: AsyncSession, transaction_id: uuid.UUID) -> dict[str, tuple[int, int]]:
    """``code -> (debit, credit)`` for one journal, summed per account."""
    rows = (
        await db.execute(
            select(
                Account.code,
                func.sum(Posting.debit_amount),
                func.sum(Posting.credit_amount),
            )
            .join(Account, Account.id == Posting.account_id)
            .where(Posting.transaction_id == transaction_id)
            .group_by(Account.code)
        )
    ).all()
    return {code: (int(debit), int(credit)) for code, debit, credit in rows}


async def _ledger_balance(db: AsyncSession, code: str) -> int:
    """Debits minus credits on one POSTED account, in pence."""
    rows = (
        await db.execute(
            select(Posting.debit_amount, Posting.credit_amount)
            .join(Transaction, Transaction.id == Posting.transaction_id)
            .join(Account, Account.id == Posting.account_id)
            .where(
                Account.code == code,
                Transaction.status == "posted",
                Transaction.entity_id == ENTITY_ID,
            )
        )
    ).all()
    return sum(int(debit) - int(credit) for debit, credit in rows)


# ---------------------------------------------------------------------------
# The purchase journal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cash_receipt_posts_dr_stock_and_cr_bank() -> None:
    async with _world() as db:
        item = await _item(db)
        received = await InventoryService.receive_stock(
            db,
            item.id,
            10,
            1000,
            bank_account_code=BANK_ACCOUNT_CODE,
            received_on=TODAY,
        )

        assert received.transaction_id is not None
        transaction = await db.get(Transaction, received.transaction_id)
        assert transaction.status == "posted"
        assert transaction.effective_date == TODAY
        assert transaction.contact_id is None
        assert await _legs(db, transaction.id) == {
            "1200": (10000, 0),
            "1010": (0, 10000),
        }
        # No rate was given: a VAT entity buys with no recoverable tax.
        assert "2220" not in await _legs(db, transaction.id)

        shelf = await InventoryService.get_item(db, item.id)
        assert shelf.quantity_on_hand == 10
        assert shelf.unit_cost_pence == 1000


@pytest.mark.asyncio
async def test_a_supplier_receipt_credits_payable_and_carries_the_contact() -> None:
    async with _world() as db:
        item = await _item(db)
        supplier_id = db.info["supplier_id"]

        received = await InventoryService.receive_stock(
            db,
            item.id,
            10,
            1000,
            supplier_id=supplier_id,
            vat_rate="20%",
        )

        transaction = await db.get(Transaction, received.transaction_id)
        assert transaction.contact_id == supplier_id
        assert transaction.effective_date == TODAY  # received_on default
        # NET 10000 + 20% VAT 2000 = gross 12000: Dr stock + Dr input tax.
        assert await _legs(db, transaction.id) == {
            "1200": (10000, 0),
            "2220": (2000, 0),
            "2000": (0, 12000),
        }
        assert (
            await _ledger_balance(db, "1200")
            + await _ledger_balance(db, "2220")
            == 12000
        )
        # Under the production binding (ENTITY_SCOPE_MODE=log, scope set by
        # _world) the receipt really posted: Dr Inventory 10000 / Dr Input VAT
        # 2000 / Cr AP 12000, and both balances are on the ledger.
        assert transaction.status == "posted"
        assert await _ledger_balance(db, "1200") == 10000
        assert await _ledger_balance(db, "2000") == -12000


@pytest.mark.asyncio
async def test_the_inventory_ledger_matches_the_stock_ledger_after_a_sale() -> None:
    async with _world() as db:
        item = await _item(db)
        await InventoryService.receive_stock(
            db, item.id, 10, 1000, bank_account_code=BANK_ACCOUNT_CODE
        )

        # Sell 3: the sale's own COGS pair is exactly what the invoice
        # builder posts (Dr Cost of Sales / Cr Stock at the stored cost).
        line = SimpleNamespace(
            id=uuid.uuid4(),
            inventory_item_id=item.id,
            quantity=3,
            cost_pence=3000,
        )
        await InventoryService.issue_for_sale(db, line)
        await db.commit()

        accounts = {
            code: await db.execute(
                select(Account).where(
                    Account.code == code, Account.entity_id == ENTITY_ID
                )
            )
            for code in ("5000", "1200")
        }
        cogs = accounts["5000"].scalar_one()
        stock = accounts["1200"].scalar_one()
        sale = await TransactionService.create_transaction(
            db,
            TransactionCreate(
                idempotency_key=uuid.uuid4(),
                description="Sale COGS",
                effective_date=TODAY,
                postings=[
                    PostingCreate(account_id=cogs.id, debit_amount=3000),
                    PostingCreate(account_id=stock.id, credit_amount=3000),
                ],
            ),
            entity_id=ENTITY_ID,
        )
        await TransactionService.post_transaction(db, sale.id)

        shelf = await InventoryService.get_item(db, item.id)
        assert shelf.quantity_on_hand == 7
        assert shelf.unit_cost_pence == 1000
        # The invariant: GL inventory == quantity on hand × unit cost.
        assert await _ledger_balance(db, "1200") == 7000
        assert shelf.quantity_on_hand * shelf.unit_cost_pence == 7000


@pytest.mark.asyncio
async def test_every_posting_is_stamped_with_its_transactions_entity() -> None:
    """A posting written NULL-scoped vanishes from its own journal.

    Under ``ENTITY_SCOPE_MODE=log`` (the production default, asserted by
    ``_world``) the tenancy loader filters ``selectinload(Transaction.postings)``
    to the request entity. A NULL-scoped posting is then invisible, so
    ``post_transaction`` sees zero legs and refuses "unbalanced 0 != 0" for a
    journal that is in fact balanced. ``create_transaction`` must stamp each
    Posting with the transaction's resolved entity.
    """
    async with _world() as db:
        accounts = {
            code: (
                await db.execute(
                    select(Account).where(
                        Account.code == code, Account.entity_id == ENTITY_ID
                    )
                )
            ).scalar_one()
            for code in ("1200", "1010")
        }
        transaction = await TransactionService.create_transaction(
            db,
            TransactionCreate(
                idempotency_key=uuid.uuid4(),
                description="A journal under a bound entity",
                effective_date=TODAY,
                postings=[
                    PostingCreate(
                        account_id=accounts["1200"].id, debit_amount=1000
                    ),
                    PostingCreate(
                        account_id=accounts["1010"].id, credit_amount=1000
                    ),
                ],
            ),
            entity_id=ENTITY_ID,
        )

        postings = (
            (
                await db.execute(
                    select(Posting).where(
                        Posting.transaction_id == transaction.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(postings) == 2
        assert {posting.entity_id for posting in postings} == {ENTITY_ID}
        assert transaction.entity_id == ENTITY_ID

        # The scope-bound post must now see both legs and succeed.
        posted = await TransactionService.post_transaction(db, transaction.id)
        assert posted.status == "posted"
        assert await _ledger_balance(db, "1200") == 1000


# ---------------------------------------------------------------------------
# Refusals — no journal, no movement, no shelf change
# ---------------------------------------------------------------------------


async def _assert_untouched(db: AsyncSession, item_id: uuid.UUID) -> None:
    shelf = await InventoryService.get_item(db, item_id)
    assert shelf.quantity_on_hand == 0
    assert shelf.unit_cost_pence == 0
    assert (
        await db.execute(
            select(func.count()).select_from(StockMovement).where(
                StockMovement.item_id == item_id
            )
        )
    ).scalar_one() == 0
    assert (
        await db.execute(select(func.count()).select_from(Transaction))
    ).scalar_one() == 0


@pytest.mark.asyncio
async def test_a_wrong_class_inventory_account_is_refused_and_nothing_moves() -> None:
    async with _world() as db:
        # 4000 is Revenue on this chart: it cannot be debited as stock.
        item = await _item(db, inventory_code="4000")

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db, item.id, 10, 1000, bank_account_code=BANK_ACCOUNT_CODE
            )

        assert refusal.value.status_code == 422
        assert (
            refusal.value.error_type == "stock_receipt_inventory_account_invalid"
        )
        assert "4000" in refusal.value.message
        await _assert_untouched(db, item.id)


@pytest.mark.asyncio
async def test_a_bank_account_of_the_wrong_class_is_refused() -> None:
    async with _world() as db:
        item = await _item(db)

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db, item.id, 10, 1000, bank_account_code="1200"
            )

        assert refusal.value.error_type == "stock_receipt_bank_account_invalid"
        assert refusal.value.status_code == 422
        await _assert_untouched(db, item.id)


@pytest.mark.asyncio
async def test_a_receipt_with_no_payment_target_is_refused_by_name() -> None:
    async with _world() as db:
        item = await _item(db)

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(db, item.id, 10, 1000)

        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "stock_receipt_payment_required"
        assert "supplier_id" in refusal.value.message
        assert "bank_account_code" in refusal.value.message
        await _assert_untouched(db, item.id)


@pytest.mark.asyncio
async def test_two_payment_targets_are_refused_as_ambiguous() -> None:
    async with _world() as db:
        item = await _item(db)

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db,
                item.id,
                10,
                1000,
                supplier_id=db.info["supplier_id"],
                bank_account_code=BANK_ACCOUNT_CODE,
            )

        assert refusal.value.error_type == "stock_receipt_payment_ambiguous"
        await _assert_untouched(db, item.id)


@pytest.mark.asyncio
async def test_a_cross_entity_supplier_is_a_404_not_a_payable() -> None:
    async with _world() as db:
        item = await _item(db)

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db,
                item.id,
                10,
                1000,
                supplier_id=db.info["foreign_supplier_id"],
            )

        assert refusal.value.status_code == 404
        assert refusal.value.error_type == "stock_receipt_supplier_not_found"
        await _assert_untouched(db, item.id)


@pytest.mark.asyncio
async def test_an_unreadable_vat_rate_label_is_refused_by_name() -> None:
    async with _world() as db:
        item = await _item(db)

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db,
                item.id,
                10,
                1000,
                bank_account_code=BANK_ACCOUNT_CODE,
                vat_rate="twenty",
            )

        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "stock_receipt_vat_rate_invalid"
        await _assert_untouched(db, item.id)


@pytest.mark.asyncio
async def test_a_vat_rate_on_a_non_vat_entity_is_refused() -> None:
    async with _world(tax_system="none") as db:
        item = await _item(db)

        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db,
                item.id,
                10,
                1000,
                bank_account_code=BANK_ACCOUNT_CODE,
                vat_rate="20%",
            )

        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "stock_receipt_vat_unsupported"
        await _assert_untouched(db, item.id)


# ---------------------------------------------------------------------------
# Retry safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_repeated_idempotency_key_returns_one_movement_and_one_journal() -> None:
    async with _world() as db:
        item = await _item(db)
        key = uuid.uuid4()

        first = await InventoryService.receive_stock(
            db,
            item.id,
            10,
            1000,
            bank_account_code=BANK_ACCOUNT_CODE,
            idempotency_key=key,
        )
        second = await InventoryService.receive_stock(
            db,
            item.id,
            10,
            1000,
            bank_account_code=BANK_ACCOUNT_CODE,
            idempotency_key=key,
        )

        assert second.id == first.id
        assert second.transaction_id == first.transaction_id
        shelf = await InventoryService.get_item(db, item.id)
        assert shelf.quantity_on_hand == 10  # received once, not twice
        assert (
            await db.execute(
                select(func.count()).select_from(StockMovement).where(
                    StockMovement.item_id == item.id
                )
            )
        ).scalar_one() == 1
        assert (
            await db.execute(select(func.count()).select_from(Transaction))
        ).scalar_one() == 1
        assert await _ledger_balance(db, "1200") == 10000


# ---------------------------------------------------------------------------
# A POST-stage refusal compensates the whole receipt
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_post_stage_refusal_leaves_no_trace_and_the_key_retries(
    monkeypatch,
) -> None:
    """``create_transaction`` commits the draft before ``post_transaction``.

    A refusal at POST time therefore lands *after* the receipt's quantity,
    cost, movement and draft journal are already committed; without explicit
    compensation the shelf stays moved and a same-key retry is answered with
    the unposted draft. The refusal must restore the exact prior quantity and
    unit cost and delete the movement and draft, so the retry posts.
    """
    async with _world() as db:
        item = await _item(db)
        key = uuid.uuid4()
        # Prior stock (4 @ 500): the compensation must restore THESE numbers,
        # not recompute a weighted average from an empty shelf.
        await InventoryService.receive_stock(
            db, item.id, 4, 500, bank_account_code=BANK_ACCOUNT_CODE
        )
        before = await InventoryService.get_item(db, item.id)
        assert (before.quantity_on_hand, before.unit_cost_pence) == (4, 500)

        real_post = TransactionService.post_transaction

        async def _refuse_post(*_args, **_kwargs):
            raise TransactionServiceError(
                "forced post-stage refusal",
                status_code=422,
                error_type="transaction_unbalanced",
            )

        monkeypatch.setattr(
            TransactionService, "post_transaction", staticmethod(_refuse_post)
        )
        with pytest.raises(InventoryServiceError) as refusal:
            await InventoryService.receive_stock(
                db,
                item.id,
                10,
                1000,
                bank_account_code=BANK_ACCOUNT_CODE,
                idempotency_key=key,
            )
        assert refusal.value.status_code == 422
        assert refusal.value.error_type == "stock_receipt_journal_refused"

        after = await InventoryService.get_item(db, item.id)
        assert (after.quantity_on_hand, after.unit_cost_pence) == (4, 500)
        assert (
            await db.execute(
                select(func.count()).select_from(StockMovement).where(
                    StockMovement.item_id == item.id
                )
            )
        ).scalar_one() == 1  # only the first receipt's movement
        assert (
            await db.execute(select(func.count()).select_from(Transaction))
        ).scalar_one() == 1  # the draft was deleted, not left behind
        assert (
            await db.execute(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.status == "draft")
            )
        ).scalar_one() == 0
        assert (
            await db.execute(select(func.count()).select_from(Posting))
        ).scalar_one() == 2  # the draft's postings went with it
        assert await _ledger_balance(db, "1200") == 2000

        # The same key now succeeds and posts — the deleted draft freed it.
        monkeypatch.setattr(
            TransactionService, "post_transaction", staticmethod(real_post)
        )
        retried = await InventoryService.receive_stock(
            db,
            item.id,
            10,
            1000,
            bank_account_code=BANK_ACCOUNT_CODE,
            idempotency_key=key,
        )
        transaction = await db.get(Transaction, retried.transaction_id)
        assert transaction.status == "posted"
        shelf = await InventoryService.get_item(db, item.id)
        assert shelf.quantity_on_hand == 14
        # (4 × 500 + 10 × 1000) / 14, half-up.
        assert shelf.unit_cost_pence == 857
        assert (
            await db.execute(
                select(func.count()).select_from(StockMovement).where(
                    StockMovement.item_id == item.id
                )
            )
        ).scalar_one() == 2
        assert (
            await db.execute(select(func.count()).select_from(Transaction))
        ).scalar_one() == 2
        assert (
            await db.execute(select(func.count()).select_from(Posting))
        ).scalar_one() == 4
        assert await _ledger_balance(db, "1200") == 12000
