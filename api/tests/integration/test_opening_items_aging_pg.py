"""Contract F-MA-02 — AR/AP ageing and cutover verification on REAL Postgres.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database.  The
fixture seeds a fresh entity and removes only the rows that test wrote, so the
file can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_opening_items_aging_pg.py -q

No mocks: the tests drive ``OpeningItemService`` over the migrated schema and
read the ageing reports and the verify service through their real SQL.  The
worked example is the eBook's cutover: an opening TB posted against the
clearing account, four open sub-ledger items, and a statement balance that
must reconcile to the penny.

    Opening TB (stamped with the batch)          DR        CR
      bank 1200                              1,120,000
      clearing 3200                            450,000
      clearing 3200                                        200,000
      clearing 3200                                        120,000
      retained earnings 3000                             1,250,000

    Opening items (each its own two-leg journal)
      ar_invoice     500,000    Dr 1100 / Cr 3200
      ar_credit       50,000    Dr 3200 / Cr 1100
      ap_bill        200,000    Dr 3200 / Cr 2000
      bank_withdrawal 120,000   Dr 3200 / Cr 1200
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.invoice import Invoice
from src.models.migration import MigrationBatch, OpeningItem
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.services.migration_verify_service import MigrationVerifyService
from src.services.opening_item_service import OpeningItemService
from src.services.report_service import ReportService
from src.validators.migration import MigrationBatchCreate, OpeningItemCreate
from src.validators.report import ReportRunRequest

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

#: The cutover date and the report date (T0 + 30, the due date).
T0 = date(2026, 3, 31)
DUE = date(2026, 4, 30)

#: The eBook's worked-example amounts, in pence.
TB_BANK = 1_120_000
TB_AR_NET = 450_000
TB_AP_NET = 200_000
TB_UNCLEARED = 120_000
TB_RETAINED = 1_250_000
AR_INVOICE = 500_000
AR_CREDIT = 50_000
AP_BILL = 200_000
BANK_WITHDRAWAL = 120_000


# ---------------------------------------------------------------------------
# Fixture — a session on the scratch DB, cleaned after each test
# ---------------------------------------------------------------------------


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    """Delete the rows one seeded entity owns, child tables first."""
    params = {"entity_id": entity_id}
    await db.execute(
        text(
            "delete from approval_steps where approval_request_id in "
            "(select id from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id))"
        ),
        params,
    )
    await db.execute(
        text(
            "delete from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from opening_items where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from invoices where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from transactions where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from migration_batches where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from contacts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from entities where id = :entity_id"), params
    )


@pytest_asyncio.fixture
async def db():
    """A session on the scratch database with per-test cleanup."""
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        session.info["mode_a_entities"] = []
        session.info["mode_a_users"] = []
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["mode_a_entities"]):
            await _cleanup_entity(session, entity_id)
        for user_id in session.info["mode_a_users"]:
            await session.execute(
                text("delete from users where id = :user_id"),
                {"user_id": user_id},
            )
        await session.commit()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _seed(db) -> SimpleNamespace:
    """Seed one accrual entity with the worked example's chart of accounts."""
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"mode-a-aging-{suffix}@example.com",
        hashed_password="x",
        display_name="Mode A Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    db.info["mode_a_users"].append(user.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"Mode A Aging {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-06",
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=user.id,
        is_active=True,
    )
    db.add(entity)
    db.info["mode_a_entities"].append(entity.id)
    await db.flush()

    def account(code: str, name: str, category: str, type_: str) -> Account:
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

    accounts = {
        "1100": account("1100", "Trade Debtors", "Asset", "CurrentAsset"),
        "2000": account(
            "2000", "Trade Creditors", "Liability", "CurrentLiability"
        ),
        "3200": account(
            "3200", "Opening Balance Clearing", "Equity", "Equity"
        ),
        "1200": account("1200", "Bank Current Account", "Asset", "Bank"),
        "4000": account("4000", "Sales", "Revenue", "Revenue"),
        "5000": account("5000", "Office Costs", "Expense", "Expense"),
        "3000": account("3000", "Retained Earnings", "Equity", "Equity"),
    }

    contact = Contact(
        id=uuid.uuid4(),
        entity_id=entity.id,
        type="both",
        name=f"Counterparty {suffix}",
        email=f"counterparty-{suffix}@example.com",
        country="GB",
        currency="GBP",
    )
    db.add(contact)
    await db.commit()

    return SimpleNamespace(
        user=user,
        entity=entity,
        accounts=accounts,
        contact=contact,
    )


async def _batch(db, seed: SimpleNamespace) -> MigrationBatch:
    batch = await OpeningItemService.create_batch(
        db,
        MigrationBatchCreate(
            entity_id=seed.entity.id,
            source_platform="sage",
            cutover_date=T0,
            currency="GBP",
            clearing_account_code="3200",
            idempotency_key=uuid.uuid4(),
            tax_basis="accrual",
        ),
    )
    await db.commit()
    return batch


async def _post_opening_tb(
    db, seed: SimpleNamespace, batch: MigrationBatch
) -> Transaction:
    """Post the opening TB journal, stamped with the cutover batch.

    The journal balances to 1,570,000 each side: the bank the source ledger
    shows, the net AR and AP, the uncleared cheque, and the retained
    earnings that make it balance.
    """
    transaction = Transaction(
        id=uuid.uuid4(),
        entity_id=seed.entity.id,
        migration_batch_id=batch.id,
        reference=f"MIG-TB-{uuid.uuid4().hex[:6]}",
        description="Opening trial balance",
        status="posted",
        effective_date=T0,
        currency="GBP",
        total_amount=0,
    )
    db.add(transaction)
    await db.flush()

    legs = (
        (seed.accounts["1200"], TB_BANK, 0),
        (seed.accounts["3200"], TB_AR_NET, 0),
        (seed.accounts["3200"], 0, TB_AP_NET),
        (seed.accounts["3200"], 0, TB_UNCLEARED),
        (seed.accounts["3000"], 0, TB_RETAINED),
    )
    for account, debit, credit in legs:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=transaction.id,
                account_id=account.id,
                debit_amount=debit,
                credit_amount=credit,
            )
        )
    await db.commit()
    return transaction


def _item(
    seed: SimpleNamespace,
    kind: str,
    *,
    external_id: str,
    amount_minor: int,
    document_reference: str | None = None,
    due_date: date | None = DUE,
    bank_account_code: str | None = None,
) -> OpeningItemCreate:
    """A valid opening item of the given kind for the seeded entity."""
    values = {
        "kind": kind,
        "source_system": "sage",
        "external_id": external_id,
        "issue_date": T0,
        "currency": "GBP",
        "amount_minor": amount_minor,
    }
    if kind in ("ar_invoice", "ar_credit", "ap_bill", "ap_credit"):
        values.update(
            contact_id=seed.contact.id,
            document_reference=document_reference,
            due_date=due_date,
            tax_code="20%",
            tax_amount_minor=0,
        )
    else:
        values.update(bank_account_code=bank_account_code)
    return OpeningItemCreate(**values)


async def _post(db, batch: MigrationBatch, data: OpeningItemCreate, seed):
    return await OpeningItemService.post_item(
        db, batch, data, user_id=seed.user.id
    )


async def _worked_example(
    db, *, with_bank_withdrawal: bool = True
) -> tuple[SimpleNamespace, MigrationBatch, dict[str, OpeningItem]]:
    """Seed and post the eBook's worked example."""
    seed = await _seed(db)
    batch = await _batch(db, seed)
    await _post_opening_tb(db, seed, batch)

    items = {
        "ar_invoice": await _post(
            db,
            batch,
            _item(
                seed,
                "ar_invoice",
                external_id="AR-0001",
                amount_minor=AR_INVOICE,
                document_reference="INV-MIG-0001",
            ),
            seed,
        ),
        "ar_credit": await _post(
            db,
            batch,
            _item(
                seed,
                "ar_credit",
                external_id="AR-CN-0001",
                amount_minor=AR_CREDIT,
                document_reference="CN-MIG-0001",
            ),
            seed,
        ),
        "ap_bill": await _post(
            db,
            batch,
            _item(
                seed,
                "ap_bill",
                external_id="AP-0001",
                amount_minor=AP_BILL,
                document_reference="BILL-MIG-0001",
            ),
            seed,
        ),
    }
    if with_bank_withdrawal:
        items["bank_withdrawal"] = await _post(
            db,
            batch,
            _item(
                seed,
                "bank_withdrawal",
                external_id="BANK-0001",
                amount_minor=BANK_WITHDRAWAL,
                due_date=None,
                bank_account_code="1200",
            ),
            seed,
        )
    return seed, batch, items


async def _post_legacy_journal(
    db,
    seed: SimpleNamespace,
    day: date,
    postings: tuple[tuple[str, int, int], ...],
    *,
    description: str,
) -> Transaction:
    """Post an ordinary (batch-less) journal straight onto the ledger.

    The AP ageing's legacy query reads transaction rows, so a NULL
    ``migration_batch_id`` is the fact that matters here; going through
    TransactionService would only add approval noise.
    """
    transaction = Transaction(
        id=uuid.uuid4(),
        entity_id=seed.entity.id,
        contact_id=seed.contact.id,
        migration_batch_id=None,
        reference=f"JE-LEG-{uuid.uuid4().hex[:5]}",
        description=description,
        status="posted",
        effective_date=day,
        currency="GBP",
        total_amount=0,
    )
    db.add(transaction)
    await db.flush()
    for code, debit, credit in postings:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=transaction.id,
                account_id=seed.accounts[code].id,
                debit_amount=debit,
                credit_amount=credit,
            )
        )
    await db.commit()
    return transaction


def _request(template: str, end_date: date, entity_id: uuid.UUID):
    return ReportRunRequest(
        template_name=template,
        start_date=date(2026, 1, 1),
        end_date=end_date,
        entity_id=entity_id,
    )


async def _ar(db, entity_id: uuid.UUID, end_date: date = DUE):
    return await ReportService.run_ar_aging(
        db, _request("aged_ar", end_date, entity_id), entity_id=entity_id
    )


async def _ap(db, entity_id: uuid.UUID, end_date: date = DUE):
    return await ReportService.run_ap_aging(
        db, _request("aged_ap", end_date, entity_id), entity_id=entity_id
    )


# ---------------------------------------------------------------------------
# 1. The worked example
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_worked_example_ages_and_verifies_to_the_penny(db) -> None:
    seed, batch, items = await _worked_example(db)

    # --- AR: the two opening lines, with the credit negative ---
    ar = await _ar(db, seed.entity.id)
    assert ar.total_outstanding == AR_INVOICE - AR_CREDIT
    opening = [line for line in ar.lines if line.source == "opening_item"]
    assert len(opening) == 2
    by_reference = {line.invoice_reference: line for line in opening}

    invoice_line = by_reference["INV-MIG-0001"]
    assert invoice_line.invoice_id is None
    assert invoice_line.opening_item_id == items["ar_invoice"].id
    assert invoice_line.outstanding == AR_INVOICE
    assert invoice_line.contact_name == seed.contact.name
    assert invoice_line.due_date == DUE
    assert invoice_line.days_overdue == 0
    assert invoice_line.bucket == "0-30"

    credit_line = by_reference["CN-MIG-0001"]
    assert credit_line.opening_item_id == items["ar_credit"].id
    assert credit_line.outstanding == -AR_CREDIT
    assert credit_line.contact_name == seed.contact.name
    assert credit_line.due_date == DUE

    # --- AP: the one opening bill ---
    ap = await _ap(db, seed.entity.id)
    assert ap.total_outstanding == AP_BILL
    ap_opening = [line for line in ap.lines if line.source == "opening_item"]
    assert len(ap_opening) == 1
    bill_line = ap_opening[0]
    assert bill_line.opening_item_id == items["ap_bill"].id
    assert bill_line.transaction_id == items["ap_bill"].transaction_id
    assert bill_line.outstanding == AP_BILL
    assert bill_line.contact_name == seed.contact.name
    assert bill_line.due_date == DUE
    assert bill_line.effective_date == T0
    assert bill_line.account_name == "Trade Creditors"
    linked = await db.get(Transaction, items["ap_bill"].transaction_id)
    assert linked is not None
    assert bill_line.transaction_reference == linked.reference

    # --- The verify service against the batch's own postings ---
    report = await MigrationVerifyService.verify(
        db, batch, statement_balances={"1200": TB_BANK}
    )

    assert report.batch_id == batch.id
    assert report.entity_id == seed.entity.id
    assert report.as_of_date == T0
    assert report.target_tb.balanced is True
    tb = {line.account_code: line.net_amount for line in report.target_tb.accounts}
    assert tb["1100"] == TB_AR_NET
    assert tb["2000"] == -TB_AP_NET
    assert tb["3200"] == 0
    assert tb["1200"] == TB_BANK - BANK_WITHDRAWAL
    assert tb["3000"] == -TB_RETAINED

    assert report.ar_control_balance == TB_AR_NET
    assert report.ar_opening_net == AR_INVOICE - AR_CREDIT
    assert report.ar_parity == 0
    assert report.ap_control_balance == TB_AP_NET
    assert report.ap_opening_net == AP_BILL
    assert report.ap_parity == 0
    assert report.clearing_balance == 0
    assert report.bank_book_balance == TB_BANK - BANK_WITHDRAWAL
    assert report.bank_uncleared_net == -BANK_WITHDRAWAL
    assert report.bank_identity == 0
    assert report.variance == 0
    assert report.ok is True


@pytest.mark.asyncio
async def test_verify_without_statements_leaves_the_bank_out_of_ok(db) -> None:
    _, batch, _ = await _worked_example(db)

    report = await MigrationVerifyService.verify(db, batch)

    assert report.bank_book_balance is None
    assert report.bank_uncleared_net is None
    assert report.bank_identity is None
    # AR, AP and clearing still prove the cutover.
    assert report.ar_parity == 0
    assert report.ap_parity == 0
    assert report.clearing_balance == 0
    assert report.variance == 0
    assert report.ok is True


# ---------------------------------------------------------------------------
# 2. No double count — legacy rows join the reports, batch journals do not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_legacy_rows_join_the_reports_and_batch_journals_are_not_double_counted(
    db,
) -> None:
    seed, _, items = await _worked_example(db)

    legacy_invoice = Invoice(
        id=uuid.uuid4(),
        reference=f"INV-L1-{uuid.uuid4().hex[:6]}",
        contact_id=seed.contact.id,
        entity_id=seed.entity.id,
        status="sent",
        issue_date=date(2026, 1, 15),
        due_date=DUE,
        subtotal=100_000,
        vat_total=0,
        total=100_000,
        currency="GBP",
    )
    db.add(legacy_invoice)
    legacy_bill = await _post_legacy_journal(
        db,
        seed,
        T0 - timedelta(days=10),
        (("5000", 80_000, 0), ("2000", 0, 80_000)),
        description="legacy supplier bill",
    )

    ar = await _ar(db, seed.entity.id)
    assert ar.total_outstanding == 550_000  # 450,000 opening + 100,000 legacy
    by_source = {}
    for line in ar.lines:
        by_source.setdefault(line.source, []).append(line)
    assert len(by_source["opening_item"]) == 2
    assert len(by_source["invoice"]) == 1
    assert by_source["invoice"][0].invoice_id == legacy_invoice.id
    assert by_source["invoice"][0].invoice_reference == legacy_invoice.reference
    assert by_source["invoice"][0].outstanding == 100_000

    ap = await _ap(db, seed.entity.id)
    assert ap.total_outstanding == 280_000  # 200,000 opening + 80,000 legacy
    ap_legacy = [line for line in ap.lines if line.source == "transaction"]
    ap_opening = [line for line in ap.lines if line.source == "opening_item"]
    assert len(ap_legacy) == 1
    assert ap_legacy[0].transaction_id == legacy_bill.id
    assert ap_legacy[0].outstanding == 80_000
    assert ap_legacy[0].contact_name == seed.contact.name
    assert ap_legacy[0].due_date == legacy_bill.effective_date

    # The batch's own 2000 credit is represented once, by its opening item;
    # its stamped journal is not also read as a legacy bill.
    assert len(ap_opening) == 1
    assert ap_opening[0].outstanding == AP_BILL
    batch_journal_id = items["ap_bill"].transaction_id
    assert all(line.transaction_id != batch_journal_id for line in ap_legacy)


# ---------------------------------------------------------------------------
# 3. A residual fails verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_residual_makes_the_cutover_fail(db) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    await _post_opening_tb(db, seed, batch)

    # The same worked example minus the 120,000 bank withdrawal: the cheque
    # was not carried across. By verification time it has cleared at the bank
    # (statement 1,000,000), while the cutover still shows the gross 1,120,000
    # in its book. The one omission therefore shows in both probes.
    await _post(
        db,
        batch,
        _item(
            seed,
            "ar_invoice",
            external_id="AR-0001",
            amount_minor=AR_INVOICE,
            document_reference="INV-MIG-0001",
        ),
        seed,
    )
    await _post(
        db,
        batch,
        _item(
            seed,
            "ar_credit",
            external_id="AR-CN-0001",
            amount_minor=AR_CREDIT,
            document_reference="CN-MIG-0001",
        ),
        seed,
    )
    await _post(
        db,
        batch,
        _item(
            seed,
            "ap_bill",
            external_id="AP-0001",
            amount_minor=AP_BILL,
            document_reference="BILL-MIG-0001",
        ),
        seed,
    )

    report = await MigrationVerifyService.verify(
        db, batch, statement_balances={"1200": TB_BANK - BANK_WITHDRAWAL}
    )

    assert report.ar_parity == 0
    assert report.ap_parity == 0
    assert report.clearing_balance == -BANK_WITHDRAWAL
    assert report.bank_book_balance == TB_BANK
    assert report.bank_uncleared_net == 0
    assert report.bank_identity == BANK_WITHDRAWAL
    assert report.variance == 2 * BANK_WITHDRAWAL
    assert report.ok is False


# ---------------------------------------------------------------------------
# 4. An AP credit is negative and never reduces the FIFO payments pool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_ap_credit_is_negative_and_does_not_reduce_the_payments_pool(
    db,
) -> None:
    seed = await _seed(db)
    batch = await _batch(db, seed)
    await _post_opening_tb(db, seed, batch)

    await _post(
        db,
        batch,
        _item(
            seed,
            "ap_bill",
            external_id="AP-0001",
            amount_minor=AP_BILL,
            document_reference="BILL-MIG-0001",
        ),
        seed,
    )
    credit_item = await _post(
        db,
        batch,
        _item(
            seed,
            "ap_credit",
            external_id="AP-CN-0001",
            amount_minor=30_000,
            document_reference="CN-AP-MIG-0001",
        ),
        seed,
    )

    # A legacy bill and a legacy payment, so the FIFO pool is observable.
    legacy_bill = await _post_legacy_journal(
        db,
        seed,
        T0 - timedelta(days=20),
        (("5000", 80_000, 0), ("2000", 0, 80_000)),
        description="legacy supplier bill",
    )
    await _post_legacy_journal(
        db,
        seed,
        T0 - timedelta(days=10),
        (("2000", 50_000, 0), ("1200", 0, 50_000)),
        description="legacy supplier payment",
    )

    ap = await _ap(db, seed.entity.id)

    credit_lines = [
        line for line in ap.lines if line.opening_item_id == credit_item.id
    ]
    assert len(credit_lines) == 1
    assert credit_lines[0].source == "opening_item"
    assert credit_lines[0].outstanding == -30_000

    legacy_lines = [line for line in ap.lines if line.source == "transaction"]
    assert len(legacy_lines) == 1
    assert legacy_lines[0].transaction_id == legacy_bill.id
    # 80,000 − 50,000: the credit did not join the payments pool.
    assert legacy_lines[0].outstanding == 30_000

    # 30,000 legacy + 200,000 opening bill − 30,000 opening credit.
    assert ap.total_outstanding == 200_000
    assert sum(line.outstanding for line in ap.lines) == ap.total_outstanding
