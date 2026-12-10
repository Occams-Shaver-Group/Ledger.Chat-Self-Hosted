"""Contract F-MA-03 — atomic batch commit, rollback and clearing lock.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database. The
fixture seeds a fresh entity and deletes only the rows that entity owns, so
this file can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_migration_commit_pg.py -q

No mocks: the tests drive ``MigrationBatchService`` over the migrated schema
with the real ``TransactionService`` and ``OpeningItemService``, and read the
resulting rows with SQL. The worked example is the contract's payload:

    Opening TB (stamped with the batch)          DR        CR
      bank 1200                              1,120,000
      clearing 3200                            450,000
      clearing 3200                                        200,000
      clearing 3200                                        120,000
      retained earnings 3000                             1,250,000

    Opening items (each its own two-leg clearing journal)
      ar_invoice      500,000   Dr 1100 / Cr 3200
      ar_credit        50,000   Dr 3200 / Cr 1100
      ap_bill         200,000   Dr 3200 / Cr 2000
      bank_withdrawal 120,000   Dr 3200 / Cr 1200

    Future schedule
      depreciation 07/2026      10,000   Dr 5000 / Cr 1500
"""

from __future__ import annotations

import os
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.contact import Contact
from src.models.entity import Entity
from src.models.migration import MigrationBatch, OpeningItem
from src.models.transaction import Posting, Transaction, VATLine
from src.models.user import User
from src.services.migration_batch_service import (
    MigrationBatchError,
    MigrationBatchService,
)
from src.services.opening_item_service import OpeningItemService
from src.services.transaction_service import (
    AccountNotFoundError,
    TransactionService,
)
from src.validators.migration import (
    ApprovalInput,
    CutoverPostingInput,
    CutoverScheduleInput,
    MigrationApprovalRequest,
    MigrationBatchCreate,
    MigrationCommitRequest,
    MigrationRollbackRequest,
    OpeningItemCreate,
    OpeningTBInput,
)
from src.validators.transaction import PostingCreate, TransactionCreate

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

T0 = date(2026, 6, 30)
DUE = date(2026, 7, 31)
SCHEDULE_DATE = date(2026, 7, 31)

#: The contract's worked-example amounts, in pence.
TB_BANK = 1_120_000
TB_AR_NET = 450_000
TB_AP_NET = 200_000
TB_UNCLEARED = 120_000
TB_RETAINED = 1_250_000
AR_INVOICE = 500_000
AR_CREDIT = 50_000
AP_BILL = 200_000
BANK_WITHDRAWAL = 120_000
DEPRECIATION = 10_000

APPROVAL_HASH = "a" * 64
FREEZE_HASH = "b" * 64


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
        email=f"mode-a-commit-{suffix}@example.com",
        hashed_password="x",
        display_name="Mode A Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    db.info["mode_a_users"].append(user.id)
    await db.flush()

    approver = User(
        id=uuid.uuid4(),
        email=f"mode-a-approver-{suffix}@example.com",
        hashed_password="x",
        display_name="Mode A Approver",
        role="owner",
        is_active=True,
    )
    db.add(approver)
    db.info["mode_a_users"].append(approver.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"Mode A Commit {suffix} Ltd",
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
        "1200": account("1200", "Bank Current Account", "Asset", "Bank"),
        "1500": account(
            "1500", "Accumulated Depreciation", "Asset", "FixedAsset"
        ),
        "2000": account(
            "2000", "Trade Creditors", "Liability", "CurrentLiability"
        ),
        "3000": account("3000", "Retained Earnings", "Equity", "Equity"),
        "3200": account(
            "3200", "Opening Balance Clearing", "Equity", "Equity"
        ),
        "4000": account("4000", "Sales", "Revenue", "Revenue"),
        "5000": account("5000", "Depreciation Expense", "Expense", "Expense"),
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
        approver=approver,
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
            freeze_proof_hash=FREEZE_HASH,
        ),
    )
    await db.commit()
    # The four-eyes gate is a recorded row, not a name in the commit body:
    # a different active user approves the staged batch.
    await MigrationBatchService.approve_batch(
        db,
        batch.id,
        MigrationApprovalRequest(scope="staged batch + cutover date", payload_hash="a" * 64),
        seed.approver.id,
        entity_id=seed.entity.id,
    )
    return batch


def _tb_postings() -> list[CutoverPostingInput]:
    return [
        CutoverPostingInput(account_code="1200", debit_amount=TB_BANK),
        CutoverPostingInput(
            account_code="3200", credit_amount=TB_UNCLEARED
        ),
        CutoverPostingInput(account_code="3200", debit_amount=TB_AR_NET),
        CutoverPostingInput(account_code="3200", credit_amount=TB_AP_NET),
        CutoverPostingInput(
            account_code="3000", credit_amount=TB_RETAINED
        ),
    ]


def _opening_items(seed: SimpleNamespace) -> list[OpeningItemCreate]:
    """The four worked-example sub-ledger items."""
    def ar_ap(
        kind: str,
        external_id: str,
        reference: str,
        amount: int,
    ) -> OpeningItemCreate:
        return OpeningItemCreate(
            kind=kind,
            source_system="sage",
            external_id=external_id,
            contact_id=seed.contact.id,
            document_reference=reference,
            issue_date=T0,
            due_date=DUE,
            currency="GBP",
            amount_minor=amount,
            tax_code="20%",
            tax_amount_minor=0,
        )

    return [
        ar_ap("ar_invoice", "AR-0001", "INV-MIG-0001", AR_INVOICE),
        ar_ap("ar_credit", "AR-CN-0001", "CN-MIG-0001", AR_CREDIT),
        ar_ap("ap_bill", "AP-0001", "BILL-MIG-0001", AP_BILL),
        OpeningItemCreate(
            kind="bank_withdrawal",
            source_system="sage",
            external_id="BANK-0001",
            issue_date=T0,
            currency="GBP",
            amount_minor=BANK_WITHDRAWAL,
            bank_account_code="1200",
        ),
    ]


def _schedule(
    account_code: str = "1500",
) -> CutoverScheduleInput:
    return CutoverScheduleInput(
        description="Depreciation 07/2026",
        effective_date=SCHEDULE_DATE,
        postings=[
            CutoverPostingInput(
                account_code="5000", debit_amount=DEPRECIATION
            ),
            CutoverPostingInput(
                account_code=account_code, credit_amount=DEPRECIATION
            ),
        ],
    )


def _payload(
    seed: SimpleNamespace,
    *,
    tb_postings: list[CutoverPostingInput] | None = None,
    schedule_account_code: str = "1500",
    approval: ApprovalInput | None | object = ...,
    freeze_proof_hash: str | None = FREEZE_HASH,
) -> MigrationCommitRequest:
    """The contract's worked-example commit request."""
    approval_value = (
        ApprovalInput(
            name="A. Accountant",
            at=datetime(2026, 6, 30, 17, 0, tzinfo=timezone.utc),
            scope="entity + batch hash",
            hash=APPROVAL_HASH,
        )
        if approval is ...
        else approval
    )
    return MigrationCommitRequest(
        opening_tb=OpeningTBInput(
            description="MIG-TB-001",
            effective_date=T0,
            postings=tb_postings or _tb_postings(),
        ),
        opening_items=_opening_items(seed),
        schedules=[_schedule(schedule_account_code)],
        approval=approval_value,
        freeze_proof_hash=freeze_proof_hash,
        statement_balances={"1200": TB_BANK},
    )


async def _sign(
    db, batch: MigrationBatch, payload: MigrationCommitRequest
) -> MigrationCommitRequest:
    """Bind the payload's approval hash to this batch and these numbers.

    The service verifies the hash against the canonical payload digest, so a
    fixed ``'a' * 64`` is not an approval. Every realistic caller (and the
    tests) computes it with ``MigrationBatchService.approval_digest``.
    """
    if payload.approval is not None:
        payload.approval.hash = MigrationBatchService.approval_digest(
            batch, payload
        )
        batch.approval_payload_hash = (
            MigrationBatchService.payload_digest(batch, payload)
        )
        await db.commit()
    return payload


async def _batch_transactions(db, batch: MigrationBatch) -> list[Transaction]:
    return list(
        (
            await db.execute(
                select(Transaction)
                .where(Transaction.migration_batch_id == batch.id)
                .order_by(Transaction.description)
            )
        ).scalars().all()
    )


async def _batch_transaction_count(db, batch: MigrationBatch) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(Transaction.migration_batch_id == batch.id)
        )
    )


async def _batch_item_count(db, batch: MigrationBatch) -> int:
    return int(
        await db.scalar(
            select(func.count())
            .select_from(OpeningItem)
            .where(OpeningItem.batch_id == batch.id)
        )
    )


async def _clearing_is_active(db, clearing_id: uuid.UUID) -> bool:
    account = await db.get(Account, clearing_id)
    assert account is not None
    await db.refresh(account)
    return account.is_active


async def _count_commits(db, monkeypatch_close):
    """Return a callable that swaps in a counting ``db.commit``."""
    original = db.commit
    calls = {"n": 0}

    async def counting_commit():
        calls["n"] += 1
        await original()

    db.commit = counting_commit
    monkeypatch_close.append(lambda: setattr(db, "commit", original))
    return calls


# ---------------------------------------------------------------------------
# 1. The worked example commits atomically
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worked_example_commits_atomically_with_one_commit(db) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)
    payload = await _sign(db, batch, _payload(seed))

    restores: list = []
    calls = await _count_commits(db, restores)
    try:
        result = await MigrationBatchService.commit_batch(
            db, batch.id, payload, user_id=seed.user.id
        )
    finally:
        for restore in restores:
            restore()

    # The central requirement: exactly one db.commit() on the success path.
    assert calls["n"] == 1

    await db.refresh(batch)
    assert batch.status == "posted"
    assert batch.posted_at is not None
    assert batch.reversed_at is None
    assert batch.rollback_reason is None
    assert batch.approval_name == "Mode A Approver"
    assert batch.approval_scope == "staged batch + cutover date"
    assert batch.approval_hash == payload.approval.hash
    assert batch.freeze_proof_hash == FREEZE_HASH
    assert batch.counts == {
        "tb_lines": 5,
        "ar_items": 2,
        "ap_items": 1,
        "bank_items": 1,
        "schedules": 1,
    }

    assert result.batch_id == batch.id
    assert result.status == "posted"
    assert result.counts == batch.counts

    # 1 TB + 4 items + 1 schedule = 6 batch-stamped posted transactions.
    transactions = await _batch_transactions(db, batch)
    assert len(transactions) == 6
    assert all(tx.status == "posted" for tx in transactions)
    assert all(tx.migration_batch_id == batch.id for tx in transactions)
    assert all(tx.reference and tx.reference.startswith("JE-") for tx in transactions)

    by_description = {tx.description: tx for tx in transactions}
    assert "MIG-TB-001" in by_description
    assert "Depreciation 07/2026" in by_description
    assert by_description["MIG-TB-001"].effective_date == T0
    assert by_description["Depreciation 07/2026"].effective_date == SCHEDULE_DATE
    for kind in ("AR_INVOICE", "AR_CREDIT", "AP_BILL", "BANK_WITHDRAWAL"):
        assert f"MIG-{kind}-" in " ".join(by_description)

    # The clearing lock is the real account flag the transaction service reads.
    assert await _clearing_is_active(db, clearing_id) is False

    # The verify proof nets to zero across every probe.
    verify = result.verify
    assert verify.ar_control_balance == TB_AR_NET
    assert verify.ar_opening_net == AR_INVOICE - AR_CREDIT
    assert verify.ar_parity == 0
    assert verify.ap_control_balance == TB_AP_NET
    assert verify.ap_opening_net == AP_BILL
    assert verify.ap_parity == 0
    assert verify.clearing_balance == 0
    assert verify.bank_book_balance == TB_BANK - BANK_WITHDRAWAL
    assert verify.bank_uncleared_net == -BANK_WITHDRAWAL
    assert verify.bank_identity == 0
    assert verify.variance == 0
    assert verify.ok is True

    # Opening items never post Revenue, Expense or VAT.
    item_tx_ids = [
        tx.id
        for tx in transactions
        if tx.description.startswith("MIG-") and tx.description != "MIG-TB-001"
    ]
    assert len(item_tx_ids) == 4
    forbidden = (
        await db.execute(
            select(Account.category)
            .join(Posting, Posting.account_id == Account.id)
            .where(
                Posting.transaction_id.in_(item_tx_ids),
                Account.category.in_(("Revenue", "Expense")),
            )
        )
    ).scalars().all()
    assert forbidden == []
    vat_count = await db.scalar(
        select(func.count())
        .select_from(VATLine)
        .join(Posting, Posting.id == VATLine.posting_id)
        .where(Posting.transaction_id.in_(item_tx_ids))
    )
    assert vat_count == 0

    # The opening items are recorded open against those journals.
    items = list(
        (
            await db.execute(
                select(OpeningItem).where(OpeningItem.batch_id == batch.id)
            )
        ).scalars().all()
    )
    assert len(items) == 4
    assert all(item.status == "open" for item in items)
    assert all(item.transaction_id in item_tx_ids for item in items)


# ---------------------------------------------------------------------------
# 1b. A cutover that does not verify is rolled back, never posted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_verify_mismatch_rolls_the_whole_commit_back(db) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)
    batch_id = batch.id
    user_id = seed.user.id

    # The bank statement is one penny below the book: every internal parity
    # still nets, but the bank identity the caller supplied does not.
    payload = await _sign(
        db, batch,
        _payload(seed).model_copy(
            update={"statement_balances": {"1200": TB_BANK - 1}}
        ),
    )
    # Built before the refusal: the rollback expires the seeded ORM objects,
    # so a payload built afterwards cannot read seed.contact.id synchronously.
    corrected = await _sign(
        db, batch,
        _payload(seed).model_copy(
            update={"statement_balances": {"1200": TB_BANK}}
        ),
    )

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.commit_batch(
            db, batch_id, payload, user_id=user_id
        )

    error = raised.value
    assert error.error_type == "migration_verify_failed"
    assert error.status_code == 422
    assert "rolled back" in error.message

    report = error.details["verify"]
    assert report["batch_id"] == str(batch_id)
    assert report["ok"] is False
    assert report["variance"] == 1
    assert report["ar_parity"] == 0
    assert report["ap_parity"] == 0
    assert report["clearing_balance"] == 0
    assert report["bank_identity"] == 1

    # Nothing survives the refusal: no journal, no posting, no opening item,
    # no posted batch and no clearing lock.
    batch = await db.get(MigrationBatch, batch_id)
    await db.refresh(batch)
    assert batch.status == "failed"
    assert batch.posted_at is None
    assert batch.counts is None
    assert await _batch_transaction_count(db, batch) == 0
    assert await _batch_item_count(db, batch) == 0
    posting_count = await db.scalar(
        select(func.count())
        .select_from(Posting)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(Transaction.migration_batch_id == batch_id)
    )
    assert posting_count == 0
    assert await _clearing_is_active(db, clearing_id) is True

    # The refusal wrote nothing, so a corrected cutover can still commit.
    result = await MigrationBatchService.commit_batch(
        db, batch_id, corrected, user_id=user_id
    )
    await db.refresh(batch)
    assert batch.status == "posted"
    assert result.verify.ok is True
    assert await _batch_transaction_count(db, batch) == 6


# ---------------------------------------------------------------------------
# 2. Re-commit is idempotent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_recommit_returns_the_existing_result_without_posting_again(
    db,
) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)
    payload = await _sign(db, batch, _payload(seed))

    first = await MigrationBatchService.commit_batch(
        db, batch.id, payload, user_id=seed.user.id
    )
    transaction_count = await _batch_transaction_count(db, batch)
    item_count = await _batch_item_count(db, batch)

    restores: list = []
    calls = await _count_commits(db, restores)
    try:
        second = await MigrationBatchService.commit_batch(
            db, batch.id, payload, user_id=seed.user.id
        )
    finally:
        for restore in restores:
            restore()

    # No second commit and no new rows: the posted batch answers from itself.
    assert calls["n"] == 0
    assert second.batch_id == first.batch_id == batch.id
    assert second.status == "posted"
    assert second.counts == first.counts
    assert second.verify.ar_parity == 0
    assert second.verify.ap_parity == 0
    assert second.verify.clearing_balance == 0
    assert second.verify.bank_identity == 0
    assert second.verify.ok is True

    assert await _batch_transaction_count(db, batch) == transaction_count == 6
    assert await _batch_item_count(db, batch) == item_count == 4
    assert await _clearing_is_active(db, clearing_id) is False


# ---------------------------------------------------------------------------
# 3. Approval and freeze-proof refusal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_missing_approval_or_freeze_proof_refuses_before_any_post(
    db,
) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)

    # The schema refuses a blank approval and a bad hash directly.
    with pytest.raises(ValidationError):
        ApprovalInput(name="   ", scope="entity", hash=APPROVAL_HASH)
    with pytest.raises(ValidationError):
        ApprovalInput(name="A", scope="entity", hash="not-a-hash")
    with pytest.raises(ValidationError):
        _payload(seed, freeze_proof_hash="c" * 63)

    # Uppercase is refused by the schema too; a service caller can still
    # hand it through model_copy, so the service re-checks.
    uppercase = await _sign(
        db, batch,
        _payload(seed).model_copy(
            update={"freeze_proof_hash": "C" * 64}
        ),
    )

    cases = [
        (
            _payload(seed, approval=None),
            "approval_required",
        ),
        (
            await _sign(db, batch, _payload(seed, freeze_proof_hash=None)),
            "invalid_hash",
        ),
        (
            uppercase,
            "invalid_hash",
        ),
    ]
    for payload, error_type in cases:
        with pytest.raises(MigrationBatchError) as raised:
            await MigrationBatchService.commit_batch(
                db, batch.id, payload, user_id=seed.user.id
            )
        assert raised.value.error_type == error_type
        assert raised.value.status_code == 422

        await db.refresh(batch)
        assert batch.status == "staged"
        assert batch.posted_at is None
        assert await _batch_transaction_count(db, batch) == 0
        assert await _batch_item_count(db, batch) == 0
        assert await _clearing_is_active(db, clearing_id) is True


# ---------------------------------------------------------------------------
# 4. The opening TB cannot target the AR/AP control accounts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_opening_tb_control_account_lines_are_refused(db) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)

    ar_postings = [
        CutoverPostingInput(account_code="1100", debit_amount=TB_BANK),
        CutoverPostingInput(
            account_code="3200", credit_amount=TB_UNCLEARED
        ),
        CutoverPostingInput(account_code="3200", debit_amount=TB_AR_NET),
        CutoverPostingInput(account_code="3200", credit_amount=TB_AP_NET),
        CutoverPostingInput(
            account_code="3000", credit_amount=TB_RETAINED
        ),
    ]
    ap_postings = [
        CutoverPostingInput(account_code="1200", debit_amount=TB_BANK),
        CutoverPostingInput(
            account_code="3200", credit_amount=TB_UNCLEARED
        ),
        CutoverPostingInput(account_code="3200", debit_amount=TB_AR_NET),
        CutoverPostingInput(account_code="3200", credit_amount=TB_AP_NET),
        CutoverPostingInput(
            account_code="2000", credit_amount=TB_RETAINED
        ),
    ]

    for postings in (ar_postings, ap_postings):
        payload = await _sign(db, batch, _payload(seed, tb_postings=postings))
        with pytest.raises(MigrationBatchError) as raised:
            await MigrationBatchService.commit_batch(
                db, batch.id, payload, user_id=seed.user.id
            )
        assert raised.value.error_type == "tb_control_account_forbidden"
        assert raised.value.status_code == 422

        await db.refresh(batch)
        assert batch.status == "staged"
        assert await _batch_transaction_count(db, batch) == 0
        assert await _batch_item_count(db, batch) == 0
        assert await _clearing_is_active(db, clearing_id) is True


# ---------------------------------------------------------------------------
# 4b. The cutover date rules refuse before any post
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cutover_date_rules_refuse_before_any_post(db) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)

    wrong_tb_date = _payload(seed)
    wrong_tb_date.opening_tb.effective_date = date(2026, 7, 1)

    wrong_schedule_date = _payload(seed)
    wrong_schedule_date.schedules[0].effective_date = T0

    item_after_cutover = _payload(seed)
    item_after_cutover.opening_items[0].issue_date = date(2026, 7, 1)

    for payload in (wrong_tb_date, wrong_schedule_date, item_after_cutover):
        await _sign(db, batch, payload)

    cases = [
        (wrong_tb_date, "cutover_date_mismatch"),
        (wrong_schedule_date, "schedule_date_invalid"),
        (item_after_cutover, "item_after_cutover"),
    ]
    for payload, error_type in cases:
        with pytest.raises(MigrationBatchError) as raised:
            await MigrationBatchService.commit_batch(
                db, batch.id, payload, user_id=seed.user.id
            )
        assert raised.value.error_type == error_type
        assert raised.value.status_code == 422

        await db.refresh(batch)
        assert batch.status == "staged"
        assert batch.posted_at is None
        assert await _batch_transaction_count(db, batch) == 0
        assert await _batch_item_count(db, batch) == 0
        assert await _clearing_is_active(db, clearing_id) is True


# ---------------------------------------------------------------------------
# 5. Atomicity — a late failure leaves no partial ledger rows
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_late_schedule_failure_rolls_everything_back(db) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)
    batch_id = batch.id
    user_id = seed.user.id
    # The TB and all four items post before the schedule's account is
    # resolved, so the missing code proves the rollback, not a preflight.
    payload = await _sign(
        db, batch, _payload(seed, schedule_account_code="9999")
    )
    # Built before the failure: the rollback expires the seeded ORM objects.
    retry_payload = _payload(seed)

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.commit_batch(
            db, batch_id, payload, user_id=user_id
        )

    assert raised.value.error_type == "account_missing"
    assert raised.value.status_code == 422

    # The rollback expired the batch object; reload it before reading.
    batch = await db.get(MigrationBatch, batch_id)
    await db.refresh(batch)

    # Zero batch transactions, postings and opening items remain.
    assert await _batch_transaction_count(db, batch) == 0
    assert await _batch_item_count(db, batch) == 0
    posting_count = await db.scalar(
        select(func.count())
        .select_from(Posting)
        .join(Transaction, Transaction.id == Posting.transaction_id)
        .where(Transaction.migration_batch_id == batch_id)
    )
    assert posting_count == 0

    assert batch.status == "failed"
    assert batch.posted_at is None
    assert batch.counts is None
    assert await _clearing_is_active(db, clearing_id) is True

    # A failed batch may be retried with a corrected payload: the rolled-back
    # attempt left no journal for the deterministic keys to collide with.
    retry_payload = await _sign(db, batch, retry_payload)
    result = await MigrationBatchService.commit_batch(
        db, batch_id, retry_payload, user_id=user_id
    )
    await db.refresh(batch)
    assert batch.status == "posted"
    assert result.status == "posted"
    assert await _batch_transaction_count(db, batch) == 6


# ---------------------------------------------------------------------------
# 6. Rollback reverses the batch, voids the items and frees the clearing lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rollback_reverses_the_batch_and_releases_the_clearing_lock(
    db,
) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    bank_id = seed.accounts["1200"].id
    entity_id = seed.entity.id
    user_id = seed.user.id
    batch = await _batch(db, seed)
    batch_id = batch.id
    payload = await _sign(db, batch, _payload(seed))
    await MigrationBatchService.commit_batch(
        db, batch_id, payload, user_id=user_id
    )

    # The clearing lock is real: the transaction service refuses the inactive
    # account before it writes anything.
    blocked = TransactionCreate(
        description="post-cutover attempt",
        effective_date=T0,
        currency="GBP",
        postings=[
            PostingCreate(account_id=bank_id, debit_amount=100),
            PostingCreate(account_id=clearing_id, credit_amount=100),
        ],
        idempotency_key=uuid.uuid4(),
    )
    with pytest.raises(AccountNotFoundError):
        await TransactionService.create_transaction(
            db, blocked, entity_id=entity_id
        )
    await db.rollback()

    restores: list = []
    calls = await _count_commits(db, restores)
    try:
        result = await MigrationBatchService.rollback_batch(
            db,
            batch_id,
            MigrationRollbackRequest(reason="read-back mismatch"),
            user_id=user_id,
        )
    finally:
        for restore in restores:
            restore()

    # One atomic commit for the reversal: originals, reversing rows, voided
    # items, the batch row and the clearing release all become visible at once.
    assert calls["n"] == 1

    batch = await db.get(MigrationBatch, batch_id)
    await db.refresh(batch)
    assert batch.status == "reversed"
    assert batch.reversed_at is not None
    assert batch.reversed_by == user_id
    assert batch.rollback_reason == "read-back mismatch"
    assert result.status == "reversed"
    assert result.counts["tb_lines"] == 5

    # Six originals reversed and six reversing rows stamped with the batch id.
    transactions = await _batch_transactions(db, batch)
    originals = [tx for tx in transactions if not (tx.description or "").startswith("Reversal of ")]
    reversals = [tx for tx in transactions if (tx.description or "").startswith("Reversal of ")]
    assert len(originals) == 6
    assert len(reversals) == 6
    assert all(tx.status == "reversed" for tx in originals)
    assert all(tx.status == "posted" for tx in reversals)
    assert all(tx.migration_batch_id == batch_id for tx in reversals)
    assert all(tx.reference and tx.reference.startswith("JE-") for tx in reversals)
    # The inverse belongs to the cutover's period, not to the day of the click.
    assert all(tx.effective_date == T0 for tx in reversals)

    # Every item is void and the proof nets to zero.
    items = list(
        (
            await db.execute(
                select(OpeningItem).where(OpeningItem.batch_id == batch.id)
            )
        ).scalars().all()
    )
    assert len(items) == 4
    assert all(item.status == "void" for item in items)

    assert result.verify.ar_parity == 0
    assert result.verify.ap_parity == 0
    assert result.verify.clearing_balance == 0
    assert result.verify.variance == 0
    assert result.verify.ok is True

    # The clearing account is active again, so a normal posting works.
    assert await _clearing_is_active(db, clearing_id) is True
    allowed = TransactionCreate(
        description="post-rollback usage",
        effective_date=T0,
        currency="GBP",
        postings=[
            PostingCreate(account_id=bank_id, debit_amount=100),
            PostingCreate(account_id=clearing_id, credit_amount=100),
        ],
        idempotency_key=uuid.uuid4(),
    )
    normal = await TransactionService.create_transaction(
        db, allowed, entity_id=entity_id
    )
    posted = await TransactionService.post_transaction(
        db, normal.id, entity_id=entity_id
    )
    assert posted.status == "posted"

    # Repeating the rollback is idempotent: no new reversing rows.
    reversal_count = len(reversals)
    repeat = await MigrationBatchService.rollback_batch(
        db,
        batch_id,
        MigrationRollbackRequest(reason="read-back mismatch"),
        user_id=user_id,
    )
    assert repeat.status == "reversed"
    assert repeat.verify.variance == 0
    assert repeat.verify.ok is True
    assert (
        len(
            [
                tx
                for tx in await _batch_transactions(db, batch)
                if (tx.description or "").startswith("Reversal of ")
            ]
        )
        == reversal_count
    )


# ---------------------------------------------------------------------------
# 7. The route is authenticated and typed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_commit_route_requires_auth_and_returns_the_typed_result(
    db,
) -> None:
    from httpx import ASGITransport, AsyncClient

    from src.config.database import get_db
    from src.index import app
    from src.middleware.auth import get_current_user

    seed = await _seed(db)
    batch = await _batch(db, seed)
    payload = await _sign(db, batch, _payload(seed))

    url = f"/api/v1/migration/batches/{batch.id}/commit"
    previous_auth = app.dependency_overrides.get(get_current_user)
    app.dependency_overrides.pop(get_current_user, None)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                url, json=payload.model_dump(mode="json")
            )
    finally:
        if previous_auth is not None:
            app.dependency_overrides[get_current_user] = previous_auth

    assert response.status_code == 401

    app.dependency_overrides[get_db] = lambda: db
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                url, json=payload.model_dump(mode="json")
            )
            unknown = await client.post(
                f"/api/v1/migration/batches/{uuid.uuid4()}/commit",
                json=payload.model_dump(mode="json"),
            )
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["batch_id"] == str(batch.id)
    assert body["status"] == "posted"
    assert body["counts"] == {
        "tb_lines": 5,
        "ar_items": 2,
        "ap_items": 1,
        "bank_items": 1,
        "schedules": 1,
    }
    assert body["verify"]["ar_parity"] == 0
    assert body["verify"]["ap_parity"] == 0
    assert body["verify"]["clearing_balance"] == 0
    assert body["verify"]["bank_identity"] == 0
    assert body["verify"]["ok"] is True

    assert unknown.status_code == 404, unknown.text

    await db.refresh(batch)
    assert batch.status == "posted"
    assert await _batch_transaction_count(db, batch) == 6


# ---------------------------------------------------------------------------
# 8. Rollback auditability and the deployed schema
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_rollback_is_refused_and_leaves_the_batch_posted(
    db,
) -> None:
    seed = await _seed(db)
    clearing_id = seed.accounts["3200"].id
    batch = await _batch(db, seed)
    batch_id = batch.id
    await MigrationBatchService.commit_batch(
        db, batch_id, await _sign(db, batch, _payload(seed)), user_id=seed.user.id
    )

    with pytest.raises(MigrationBatchError) as raised:
        await MigrationBatchService.rollback_batch(
            db,
            batch_id,
            MigrationRollbackRequest(reason="anonymous attempt"),
            user_id=None,
        )

    assert raised.value.error_type == "authentication_required"
    assert raised.value.status_code == 401

    batch = await db.get(MigrationBatch, batch_id)
    await db.refresh(batch)
    assert batch.status == "posted"
    assert batch.reversed_by is None
    transactions = await _batch_transactions(db, batch)
    assert len(transactions) == 6
    assert all(not (tx.description or "").startswith("Reversal of ") for tx in transactions)
    assert await _clearing_is_active(db, clearing_id) is False


@pytest.mark.asyncio
async def test_the_deployed_schema_has_the_reversed_by_head(db) -> None:
    version = await db.scalar(text("select version_num from alembic_version"))
    assert version == "061"

    column = await db.scalar(
        text(
            "select column_name from information_schema.columns "
            "where table_name = 'migration_batches' "
            "and column_name = 'reversed_by'"
        )
    )
    assert column == "reversed_by"

    foreign_key = await db.scalar(
        text(
            "select count(*) from information_schema.table_constraints "
            "where table_name = 'migration_batches' "
            "and constraint_name = 'fk_migration_batches_reversed_by_users'"
        )
    )
    assert foreign_key == 1
