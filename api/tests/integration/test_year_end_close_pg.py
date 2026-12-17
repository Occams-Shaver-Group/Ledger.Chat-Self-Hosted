"""Year-end close/reopen lifecycle on REAL Postgres (Slice 3).

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database.
Each test seeds its own users/entities/accounts and the fixture deletes only
those rows (and restores ``ApprovalSettings``) afterwards.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_year_end_close_pg.py -q
"""

from __future__ import annotations

import hashlib
import os
import uuid
from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.approval import ApprovalRequest, ApprovalStep
from src.models.entity import Entity
from src.models.transaction import Posting, Transaction
from src.models.user import User
from src.models.year_end import (
    FilingPeriod,
    FiscalYearClose,
    PeriodLock,
    YearEndAuditEvent,
    YearEndPackFile,
)
from src.services.year_end_close_service import (
    YearEndApprovalRequiredError,
    YearEndAuthorizationError,
    YearEndBlockedError,
    YearEndCloseService,
    YearEndStateError,
    close_idempotency_key,
)

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

FY_START = date(2025, 4, 1)
FY_END = date(2026, 3, 31)


# ---------------------------------------------------------------------------
# Fixture — per-test session, owned rows cleaned, settings restored
# ---------------------------------------------------------------------------


async def _delete_approval_request(db, request_id: uuid.UUID) -> None:
    params = {"request_id": request_id}
    await db.execute(
        text(
            "delete from approval_steps where approval_request_id = :request_id"
        ),
        params,
    )
    await db.execute(
        text(
            "update fiscal_year_closes set approval_request_id = null "
            "where approval_request_id = :request_id"
        ),
        params,
    )
    await db.execute(
        text("delete from approval_requests where id = :request_id"),
        params,
    )


async def _cleanup_entity(db, entity_id: uuid.UUID) -> None:
    """Delete the rows one seeded entity owns, child tables first."""
    params = {"entity_id": entity_id}
    request_ids: set[uuid.UUID] = set()
    rows = await db.execute(
        text(
            "select approval_request_id from fiscal_year_closes "
            "where entity_id = :entity_id "
            "and approval_request_id is not null"
        ),
        params,
    )
    request_ids.update(row[0] for row in rows)
    rows = await db.execute(
        text(
            "select id from approval_requests where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    request_ids.update(row[0] for row in rows)
    for request_id in request_ids:
        await _delete_approval_request(db, request_id)

    await db.execute(
        text("delete from period_locks where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from year_end_audit_events where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text(
            "delete from year_end_pack_files where close_id in "
            "(select id from fiscal_year_closes where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from fiscal_year_closes where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from vat_periods where entity_id = :entity_id"), params
    )
    await db.execute(
        text(
            "delete from reconciliation_sessions where bank_account_id in "
            "(select id from bank_accounts where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from bank_accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from migration_batches where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from invoices where entity_id = :entity_id"), params
    )
    await db.execute(
        text(
            "delete from postings where transaction_id in "
            "(select id from transactions where entity_id = :entity_id)"
        ),
        params,
    )
    await db.execute(
        text("delete from transactions where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from accounts where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from filing_periods where entity_id = :entity_id"), params
    )
    await db.execute(
        text("delete from entities where id = :entity_id"), params
    )


async def _cleanup_user(db, user_id: uuid.UUID) -> None:
    """Delete any approval requests a seeded user made, then the user."""
    params = {"user_id": user_id}
    rows = await db.execute(
        text("select id from approval_requests where requested_by = :user_id"),
        params,
    )
    for (request_id,) in list(rows):
        await _delete_approval_request(db, request_id)
    await db.execute(
        text("delete from users where id = :user_id"), params
    )


@pytest_asyncio.fixture
async def db():
    """A session on the scratch database with per-test cleanup."""
    engine = create_async_engine(URL, future=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, autoflush=False)
    async with factory() as session:
        session.info["yec_entities"] = []
        session.info["yec_users"] = []
        snapshot = (
            await session.execute(
                text(
                    "select dual_approval_enabled, "
                    "dual_approval_threshold_pence, updated_by "
                    "from approval_settings where id = 1"
                )
            )
        ).first()
        session.info["yec_settings"] = snapshot
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["yec_entities"]):
            await _cleanup_entity(session, entity_id)
        if snapshot is not None:
            await session.execute(
                text(
                    "update approval_settings set "
                    "dual_approval_enabled = :dual, "
                    "dual_approval_threshold_pence = :threshold, "
                    "updated_by = :updated_by where id = 1"
                ),
                {
                    "dual": snapshot[0],
                    "threshold": snapshot[1],
                    "updated_by": snapshot[2],
                },
            )
        else:
            await session.execute(
                text("delete from approval_settings where id = 1")
            )
        for user_id in session.info["yec_users"]:
            await _cleanup_user(session, user_id)
        await session.commit()
    await engine.dispose()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _make_user(db, *, role: str = "owner") -> User:
    suffix = uuid.uuid4().hex[:12]
    user = User(
        id=uuid.uuid4(),
        email=f"yec-{role}-{suffix}@example.com",
        hashed_password="x",
        display_name=f"YEC {role.title()} {suffix}",
        role=role,
        is_active=True,
    )
    db.add(user)
    db.info["yec_users"].append(user.id)
    await db.flush()
    return user


async def _make_account(
    db,
    entity_id: uuid.UUID,
    code: str,
    name: str,
    category: str,
    type_: str,
) -> Account:
    row = Account(
        id=uuid.uuid4(),
        entity_id=entity_id,
        code=code,
        name=name,
        category=category,
        type=type_,
        is_active=True,
    )
    db.add(row)
    return row


async def _seed_entity(
    db,
    owner: User,
    *,
    filing_period: bool = True,
) -> SimpleNamespace:
    suffix = uuid.uuid4().hex[:10]
    entity = Entity(
        id=uuid.uuid4(),
        name=f"Year End {suffix} Ltd",
        legal_type="limited_company",
        framework="uk-gaap",
        fiscal_year_start="04-01",
        vat_registered=True,
        country="GB",
        currency="GBP",
        jurisdiction="GB",
        tax_system="vat",
        accounting_basis="accrual",
        ledger_name=f"entity-{uuid.uuid4().hex[:8]}",
        created_by=owner.id,
        is_active=True,
    )
    db.add(entity)
    db.info["yec_entities"].append(entity.id)
    await db.flush()

    accounts = {
        "1200": await _make_account(
            db, entity.id, "1200", "Bank Current Account", "Asset", "Bank"
        ),
        "3000": await _make_account(
            db, entity.id, "3000", "Retained Earnings", "Equity", "Equity"
        ),
        "4000": await _make_account(
            db, entity.id, "4000", "Sales Revenue", "Revenue", "Revenue"
        ),
        "5000": await _make_account(
            db, entity.id, "5000", "Operating Expenses", "Expense", "Expense"
        ),
    }
    if filing_period:
        db.add(
            FilingPeriod(
                id=uuid.uuid4(),
                entity_id=entity.id,
                regime="uk_ct",
                start_date=FY_START,
                end_date=FY_END,
                label="CT accounting period 2025-04-01 to 2026-03-31",
            )
        )
    await db.commit()
    return SimpleNamespace(user=owner, entity=entity, accounts=accounts)


async def _post_tx(
    db,
    entity: Entity,
    effective_date: date,
    lines: list[tuple[Account, int, int]],
    *,
    description: str = "Test entry",
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        reference=f"JE-T-{uuid.uuid4().hex[:8]}",
        description=description,
        status="posted",
        effective_date=effective_date,
        currency=entity.currency,
        total_amount=sum(debit for _, debit, _ in lines),
        recorded_at=datetime.now(timezone.utc),
    )
    db.add(tx)
    await db.flush()
    for account, debit, credit in lines:
        db.add(
            Posting(
                id=uuid.uuid4(),
                transaction_id=tx.id,
                account_id=account.id,
                debit_amount=debit,
                credit_amount=credit,
                description=description,
            )
        )
    await db.commit()
    return tx


async def _draft_tx(
    db, entity: Entity, effective_date: date
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        description="Unposted draft",
        status="draft",
        effective_date=effective_date,
        currency=entity.currency,
        total_amount=0,
    )
    db.add(tx)
    await db.commit()
    return tx


async def _seed_revenue_and_expense(db, seed: SimpleNamespace) -> None:
    await _post_tx(
        db,
        seed.entity,
        date(2025, 6, 15),
        [
            (seed.accounts["1200"], 100_000, 0),
            (seed.accounts["4000"], 0, 100_000),
        ],
        description="Sale",
    )
    await _post_tx(
        db,
        seed.entity,
        date(2025, 9, 20),
        [
            (seed.accounts["5000"], 40_000, 0),
            (seed.accounts["1200"], 0, 40_000),
        ],
        description="Expense",
    )


# ---------------------------------------------------------------------------
# Query helpers (independent SQL, not the service's own helpers)
# ---------------------------------------------------------------------------


async def _fresh_close(db, close_id: uuid.UUID) -> FiscalYearClose:
    stmt = (
        select(FiscalYearClose)
        .where(FiscalYearClose.id == close_id)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one()


async def _fresh_lock(db, entity_id: uuid.UUID) -> PeriodLock | None:
    stmt = (
        select(PeriodLock)
        .where(PeriodLock.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def _fresh_request(
    db, request_id: uuid.UUID
) -> ApprovalRequest:
    stmt = (
        select(ApprovalRequest)
        .where(ApprovalRequest.id == request_id)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one()


async def _steps(db, request_id: uuid.UUID) -> list[ApprovalStep]:
    stmt = (
        select(ApprovalStep)
        .where(ApprovalStep.approval_request_id == request_id)
        .order_by(ApprovalStep.level)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _postings(db, tx_id: uuid.UUID) -> list[Posting]:
    stmt = (
        select(Posting)
        .where(Posting.transaction_id == tx_id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(stmt)).scalars().all())


async def _pl_balances(
    db, entity_id: uuid.UUID, through_date: date
) -> dict[uuid.UUID, int]:
    coalesced = func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )
    stmt = (
        select(
            Account.id,
            func.sum(Posting.debit_amount - Posting.credit_amount),
        )
        .select_from(Account)
        .join(Posting, Posting.account_id == Account.id)
        .join(Transaction, Posting.transaction_id == Transaction.id)
        .where(
            Transaction.entity_id == entity_id,
            Transaction.status.in_(("posted", "reversed")),
            coalesced <= through_date,
            Account.category.in_(("Revenue", "Expense")),
        )
        .group_by(Account.id)
    )
    rows = (await db.execute(stmt)).all()
    return {account_id: int(total or 0) for account_id, total in rows}


async def _credit_positive_balance(
    db,
    entity_id: uuid.UUID,
    account_id: uuid.UUID,
    through_date: date,
) -> int:
    coalesced = func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )
    stmt = (
        select(
            func.coalesce(
                func.sum(Posting.credit_amount - Posting.debit_amount), 0
            )
        )
        .select_from(Posting)
        .join(Transaction, Posting.transaction_id == Transaction.id)
        .where(
            Transaction.entity_id == entity_id,
            Posting.account_id == account_id,
            Transaction.status.in_(("posted", "reversed")),
            coalesced <= through_date,
        )
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


async def _trial_totals(
    db, entity_id: uuid.UUID, through_date: date
) -> tuple[int, int]:
    coalesced = func.coalesce(
        Transaction.effective_date, func.date(Transaction.recorded_at)
    )
    stmt = (
        select(
            func.coalesce(func.sum(Posting.debit_amount), 0),
            func.coalesce(func.sum(Posting.credit_amount), 0),
        )
        .select_from(Posting)
        .join(Transaction, Posting.transaction_id == Transaction.id)
        .where(
            Transaction.entity_id == entity_id,
            Transaction.status.in_(("posted", "reversed")),
            coalesced <= through_date,
        )
    )
    row = (await db.execute(stmt)).one()
    return int(row[0] or 0), int(row[1] or 0)


async def _count_close_journals(db, entity_id: uuid.UUID) -> int:
    stmt = (
        select(func.count())
        .select_from(Transaction)
        .where(
            Transaction.entity_id == entity_id,
            Transaction.description.like("Year-end close%"),
        )
    )
    return int((await db.execute(stmt)).scalar_one())


async def _audit_events(
    db, entity_id: uuid.UUID, *, action: str | None = None
) -> list[YearEndAuditEvent]:
    stmt = (
        select(YearEndAuditEvent)
        .where(YearEndAuditEvent.entity_id == entity_id)
        .execution_options(populate_existing=True)
    )
    if action is not None:
        stmt = stmt.where(YearEndAuditEvent.action == action)
    return list((await db.execute(stmt)).scalars().all())


# ---------------------------------------------------------------------------
# 1. Single-owner close + reopen + re-close
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_owner_close_reopen_reclose(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    accounts = seed.accounts
    await _seed_revenue_and_expense(db, seed)

    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    assert close.id is not None
    assert close.status == "open"
    assert close.fiscal_year_start == FY_START
    assert close.fiscal_year_end == FY_END
    assert close.pack_version == 1

    # Re-opening the active period returns the same row (no duplicate).
    again = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    assert again.id == close.id

    periods = await YearEndCloseService.list_periods(db, seed.entity.id)
    assert [p.id for p in periods] == [close.id]

    review = await YearEndCloseService.review_period(db, close.id)
    assert review.ok is True
    assert review.close_id == close.id
    assert review.blocking == []
    assert review.warnings == []
    expected_keys = {
        "draft_journals",
        "unposted_documents",
        "open_reconciliations",
        "open_vat_periods",
        "migration_batch",
        "prior_year",
        "retained_earnings",
        "filing_period",
        "fx_revaluation",
        "bank_reconciliation",
    }
    assert {c.key for c in review.checks} == expected_keys
    assert all(c.ok for c in review.checks)
    refreshed = await _fresh_close(db, close.id)
    assert refreshed.status == "review"

    closed = await YearEndCloseService.close_period(db, close.id, owner)
    assert closed.status == "closed"
    assert closed.closed_by == owner.id
    assert closed.closed_at is not None
    assert closed.net_profit_minor == 60_000
    assert closed.retained_earnings_account_id == accounts["3000"].id
    assert closed.closing_journal_id is not None

    closing_tx = await db.get(Transaction, closed.closing_journal_id)
    assert closing_tx is not None
    assert closing_tx.status == "posted"
    assert closing_tx.effective_date == FY_END
    assert closing_tx.description == "Year-end close 2025-04-01 to 2026-03-31"
    assert closing_tx.idempotency_key == close_idempotency_key(closed.id)

    closing_postings = await _postings(db, closing_tx.id)
    mapping = {
        p.account_id: (p.debit_amount, p.credit_amount)
        for p in closing_postings
    }
    assert mapping == {
        accounts["4000"].id: (100_000, 0),
        accounts["5000"].id: (0, 40_000),
        accounts["3000"].id: (0, 60_000),
    }
    assert all(p.description == "Year-end close" for p in closing_postings)
    assert sum(p.debit_amount for p in closing_postings) == 100_000
    assert sum(p.credit_amount for p in closing_postings) == 100_000

    pl_after_close = await _pl_balances(db, seed.entity.id, FY_END)
    assert all(balance == 0 for balance in pl_after_close.values())
    assert (
        await _credit_positive_balance(
            db, seed.entity.id, accounts["3000"].id, FY_END
        )
        == 60_000
    )
    debits, credits = await _trial_totals(db, seed.entity.id, FY_END)
    assert debits == credits

    lock = await _fresh_lock(db, seed.entity.id)
    assert lock is not None
    assert lock.locked_through == FY_END
    assert lock.close_id == closed.id

    # ---- Audit rows: close + pack_generated ----
    audit_events = await _audit_events(db, seed.entity.id)
    audit_by_action = {event.action: event for event in audit_events}
    assert set(audit_by_action) == {"close", "pack_generated"}
    zip_row = (
        await db.execute(
            select(YearEndPackFile).where(
                YearEndPackFile.close_id == closed.id,
                YearEndPackFile.filename == "accounts-pack.zip",
            )
        )
    ).scalar_one()
    assert zip_row.content is not None
    expected_pack_hash = hashlib.sha256(zip_row.content).hexdigest()
    assert expected_pack_hash == zip_row.sha256
    for event in audit_by_action.values():
        assert event.close_id == closed.id
        assert event.entity_id == seed.entity.id
        assert event.actor_id == owner.id
        assert event.period_start == FY_START
        assert event.period_end == FY_END
        assert event.pack_version == 1
        assert event.pack_hash == expected_pack_hash
        assert len(event.pack_hash) == 64
        assert all(ch in "0123456789abcdef" for ch in event.pack_hash)
    pack_event = audit_by_action["pack_generated"]
    assert pack_event.reason is None
    assert pack_event.details == {"manifest_pack_version": 1}
    close_event = audit_by_action["close"]
    assert close_event.reason is None
    assert close_event.details == {
        "closing_journal_id": str(closed.closing_journal_id),
        "net_profit_minor": 60_000,
    }

    approval = await _fresh_request(db, closed.approval_request_id)
    assert approval.status == "approved"
    assert approval.approval_mode == "single"
    assert approval.total_levels == 1
    assert approval.current_level == 1
    assert approval.solo_approver is True
    assert approval.requested_by == owner.id
    assert approval.threshold_amount == 0
    assert approval.transaction_id is None
    assert approval.invoice_id is None
    assert approval.vat_return_id is None
    assert approval.reason == "Year-end close 2025-04-01 to 2026-03-31"
    steps = await _steps(db, approval.id)
    assert len(steps) == 1
    assert steps[0].level == 1
    assert steps[0].status == "approved"
    assert steps[0].approver_id == owner.id
    assert steps[0].decided_at is not None

    # ---- Reopen ----
    old_approval_id = closed.approval_request_id
    reopened = await YearEndCloseService.reopen_period(
        db, closed.id, owner, "  Correct expense classification  "
    )
    assert reopened.status == "reopened"
    assert reopened.reopened_by == owner.id
    assert reopened.reopened_at is not None
    assert reopened.reopen_reason == "Correct expense classification"
    assert reopened.pack_superseded_at is not None
    assert reopened.reversal_journal_id is not None
    assert reopened.reversal_journal_id != closed.closing_journal_id

    reversal_tx = await db.get(Transaction, reopened.reversal_journal_id)
    assert reversal_tx is not None
    assert reversal_tx.status == "posted"
    assert reversal_tx.effective_date == FY_END
    reversal_postings = await _postings(db, reversal_tx.id)
    assert sum(p.debit_amount for p in reversal_postings) == 100_000
    assert sum(p.credit_amount for p in reversal_postings) == 100_000

    original_closing = await db.get(Transaction, closed.closing_journal_id)
    assert original_closing.status == "reversed"

    pl_after_reopen = await _pl_balances(db, seed.entity.id, FY_END)
    assert pl_after_reopen.get(accounts["4000"].id) == -100_000
    assert pl_after_reopen.get(accounts["5000"].id) == 40_000
    assert (
        await _credit_positive_balance(
            db, seed.entity.id, accounts["3000"].id, FY_END
        )
        == 0
    )
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock is not None
    assert lock.locked_through is None
    assert lock.close_id is None

    assert reopened.approval_request_id != old_approval_id
    reopen_approval = await _fresh_request(
        db, reopened.approval_request_id
    )
    assert reopen_approval.status == "approved"
    assert reopen_approval.approval_mode == "single"
    assert reopen_approval.solo_approver is True
    assert "Correct expense classification" in (reopen_approval.reason or "")

    # ---- Audit row: reopen ----
    reopen_events = await _audit_events(db, seed.entity.id, action="reopen")
    assert len(reopen_events) == 1
    reopen_event = reopen_events[0]
    assert reopen_event.close_id == closed.id
    assert reopen_event.entity_id == seed.entity.id
    assert reopen_event.actor_id == owner.id
    assert reopen_event.period_start == FY_START
    assert reopen_event.period_end == FY_END
    assert reopen_event.pack_version == 1
    assert reopen_event.pack_hash == expected_pack_hash
    assert reopen_event.reason == "Correct expense classification"
    assert reopen_event.details == {
        "reversal_journal_id": str(reopened.reversal_journal_id)
    }

    # ---- Re-open creates a new row with pack_version 2 ----
    new_close = await YearEndCloseService.open_period(
        db, seed.entity.id, FY_END
    )
    assert new_close.id != closed.id
    assert new_close.status == "open"
    assert new_close.pack_version == 2
    old_row = await _fresh_close(db, closed.id)
    assert old_row.status == "reopened"

    reclosed = await YearEndCloseService.close_period(db, new_close.id, owner)
    assert reclosed.status == "closed"
    assert reclosed.net_profit_minor == 60_000
    assert reclosed.closing_journal_id is not None
    assert reclosed.closing_journal_id != closed.closing_journal_id

    new_closing_tx = await db.get(Transaction, reclosed.closing_journal_id)
    assert new_closing_tx.status == "posted"
    assert new_closing_tx.idempotency_key == close_idempotency_key(reclosed.id)
    assert new_closing_tx.idempotency_key != close_idempotency_key(closed.id)
    assert new_closing_tx.description == "Year-end close 2025-04-01 to 2026-03-31"

    pl_after_reclose = await _pl_balances(db, seed.entity.id, FY_END)
    assert all(balance == 0 for balance in pl_after_reclose.values())
    assert (
        await _credit_positive_balance(
            db, seed.entity.id, accounts["3000"].id, FY_END
        )
        == 60_000
    )
    debits2, credits2 = await _trial_totals(db, seed.entity.id, FY_END)
    assert debits2 == credits2
    lock2 = await _fresh_lock(db, seed.entity.id)
    assert lock2.locked_through == FY_END
    assert lock2.close_id == reclosed.id

    assert reclosed.approval_request_id not in (
        None,
        old_approval_id,
        reopened.approval_request_id,
    )
    new_approval = await _fresh_request(db, reclosed.approval_request_id)
    assert new_approval.status == "approved"
    assert new_approval.approval_mode == "single"
    assert new_approval.solo_approver is True

    reclose_events = [
        event
        for event in await _audit_events(db, seed.entity.id)
        if event.close_id == reclosed.id
    ]
    assert {event.action for event in reclose_events} == {
        "close",
        "pack_generated",
    }
    assert all(event.pack_version == 2 for event in reclose_events)
    assert all(event.actor_id == owner.id for event in reclose_events)
    assert all(
        event.pack_hash is not None and len(event.pack_hash) == 64
        for event in reclose_events
    )


# ---------------------------------------------------------------------------
# 2. Dual approval for close and reopen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dual_approval_close_and_reopen(db) -> None:
    owner_a = await _make_user(db, role="owner")
    owner_b = await _make_user(db, role="admin")
    seed = await _seed_entity(db, owner_a)
    await _seed_revenue_and_expense(db, seed)

    await db.execute(
        text(
            "update approval_settings set dual_approval_enabled = true "
            "where id = 1"
        )
    )
    await db.commit()

    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    review = await YearEndCloseService.review_period(db, close.id)
    assert review.ok is True

    # First call by A: pending dual request committed, approval required.
    with pytest.raises(YearEndApprovalRequiredError) as excinfo:
        await YearEndCloseService.close_period(db, close.id, owner_a)
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "approval_required"
    request_id = excinfo.value.approval_request_id
    assert isinstance(request_id, uuid.UUID)

    fresh = await _fresh_close(db, close.id)
    assert fresh.status == "review"
    assert fresh.closing_journal_id is None
    assert fresh.net_profit_minor is None
    assert fresh.approval_request_id == request_id
    assert await _count_close_journals(db, seed.entity.id) == 0
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock is None or lock.locked_through is None

    request = await _fresh_request(db, request_id)
    assert request.status == "pending"
    assert request.approval_mode == "dual"
    assert request.total_levels == 2
    assert request.current_level == 2
    assert request.solo_approver is False
    assert request.requested_by == owner_a.id
    assert request.threshold_amount == 0
    assert request.reason == "Year-end close 2025-04-01 to 2026-03-31"
    assert request.transaction_id is None
    assert request.invoice_id is None
    assert request.vat_return_id is None
    steps = await _steps(db, request_id)
    assert len(steps) == 2
    assert steps[0].level == 1
    assert steps[0].status == "approved"
    assert steps[0].approver_id == owner_a.id
    assert steps[0].decided_at is not None
    assert steps[1].level == 2
    assert steps[1].status == "pending"
    assert steps[1].approver_id is None
    assert steps[1].decided_at is None

    # Same actor retry is refused with 403.
    with pytest.raises(YearEndAuthorizationError) as excinfo:
        await YearEndCloseService.close_period(db, close.id, owner_a)
    assert excinfo.value.status_code == 403
    assert excinfo.value.error_type == "second_approver_required"
    still = await _fresh_close(db, close.id)
    assert still.status == "review"
    assert await _count_close_journals(db, seed.entity.id) == 0

    # Distinct owner/admin B completes the close.
    closed = await YearEndCloseService.close_period(db, close.id, owner_b)
    assert closed.status == "closed"
    assert closed.closed_by == owner_b.id
    assert closed.net_profit_minor == 60_000
    assert closed.closing_journal_id is not None

    request = await _fresh_request(db, request_id)
    assert request.status == "approved"
    assert request.approval_mode == "dual"
    assert request.solo_approver is False
    steps = await _steps(db, request_id)
    assert [s.status for s in steps] == ["approved", "approved"]
    assert steps[0].approver_id == owner_a.id
    assert steps[1].approver_id == owner_b.id
    assert all(s.decided_at is not None for s in steps)

    # ---- Reopen requires its own dual approval ----
    with pytest.raises(YearEndApprovalRequiredError) as excinfo:
        await YearEndCloseService.reopen_period(
            db, close.id, owner_a, "Correct error"
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "approval_required"
    reopen_request_id = excinfo.value.approval_request_id
    assert reopen_request_id != request_id

    still_closed = await _fresh_close(db, close.id)
    assert still_closed.status == "closed"
    assert still_closed.reversal_journal_id is None
    assert still_closed.approval_request_id == reopen_request_id
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock.locked_through == FY_END
    assert lock.close_id == close.id

    reopen_request = await _fresh_request(db, reopen_request_id)
    assert reopen_request.status == "pending"
    assert reopen_request.approval_mode == "dual"
    assert reopen_request.total_levels == 2
    assert reopen_request.current_level == 2
    assert reopen_request.solo_approver is False
    assert reopen_request.requested_by == owner_a.id
    assert reopen_request.reason == (
        "Year-end reopen 2025-04-01 to 2026-03-31: Correct error"
    )
    reopen_steps = await _steps(db, reopen_request_id)
    assert len(reopen_steps) == 2
    assert reopen_steps[0].status == "approved"
    assert reopen_steps[0].approver_id == owner_a.id
    assert reopen_steps[1].status == "pending"

    with pytest.raises(YearEndAuthorizationError) as excinfo:
        await YearEndCloseService.reopen_period(
            db, close.id, owner_a, "Correct error"
        )
    assert excinfo.value.status_code == 403
    assert excinfo.value.error_type == "second_approver_required"

    reopened = await YearEndCloseService.reopen_period(
        db, close.id, owner_b, "Correct error"
    )
    assert reopened.status == "reopened"
    assert reopened.reopened_by == owner_b.id
    assert reopened.reversal_journal_id is not None
    assert reopened.reopen_reason == "Correct error"

    reopen_request = await _fresh_request(db, reopen_request_id)
    assert reopen_request.status == "approved"
    assert reopen_request.approval_mode == "dual"
    assert reopen_request.solo_approver is False
    reopen_steps = await _steps(db, reopen_request_id)
    assert [s.status for s in reopen_steps] == ["approved", "approved"]
    assert reopen_steps[0].approver_id == owner_a.id
    assert reopen_steps[1].approver_id == owner_b.id
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock.locked_through is None


# ---------------------------------------------------------------------------
# 3. Latest-year-only reopen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reopen_latest_year_only(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)

    earlier = FiscalYearClose(
        id=uuid.uuid4(),
        entity_id=seed.entity.id,
        fiscal_year_start=FY_START,
        fiscal_year_end=FY_END,
        status="closed",
        pack_version=1,
        net_profit_minor=0,
        closed_at=datetime.now(timezone.utc),
        closed_by=owner.id,
    )
    later = FiscalYearClose(
        id=uuid.uuid4(),
        entity_id=seed.entity.id,
        fiscal_year_start=date(2026, 4, 1),
        fiscal_year_end=date(2027, 3, 31),
        status="open",
        pack_version=1,
    )
    db.add_all([earlier, later])
    await db.flush()
    db.add(
        PeriodLock(
            entity_id=seed.entity.id,
            locked_through=FY_END,
            close_id=earlier.id,
        )
    )
    await db.commit()

    with pytest.raises(YearEndStateError) as excinfo:
        await YearEndCloseService.reopen_period(
            db, earlier.id, owner, "Fix earlier year"
        )
    assert excinfo.value.status_code == 409
    assert "later fiscal year" in excinfo.value.message.lower()

    unchanged = await _fresh_close(db, earlier.id)
    assert unchanged.status == "closed"
    assert unchanged.reversal_journal_id is None
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock.locked_through == FY_END
    assert lock.close_id == earlier.id

    # A later *closed* year blocks an earlier reopen just the same.
    later.status = "closed"
    later.closed_at = datetime.now(timezone.utc)
    later.closed_by = owner.id
    await db.commit()
    with pytest.raises(YearEndStateError) as excinfo:
        await YearEndCloseService.reopen_period(
            db, earlier.id, owner, "Fix earlier year"
        )
    assert excinfo.value.status_code == 409


# ---------------------------------------------------------------------------
# 4. Zero-activity close and reopen
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_zero_activity_close_and_reopen(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)

    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    review = await YearEndCloseService.review_period(db, close.id)
    assert review.ok is True

    closed = await YearEndCloseService.close_period(db, close.id, owner)
    assert closed.status == "closed"
    assert closed.net_profit_minor == 0
    assert closed.closing_journal_id is None
    assert closed.reversal_journal_id is None
    assert closed.closed_by == owner.id

    zero_events = {
        event.action: event
        for event in await _audit_events(db, seed.entity.id)
    }
    assert set(zero_events) == {"close", "pack_generated"}
    assert zero_events["close"].details == {
        "closing_journal_id": None,
        "net_profit_minor": 0,
    }
    assert zero_events["pack_generated"].details == {
        "manifest_pack_version": 1
    }
    assert zero_events["close"].pack_hash is not None
    assert len(zero_events["close"].pack_hash) == 64
    assert (
        zero_events["close"].pack_hash
        == zero_events["pack_generated"].pack_hash
    )

    lock = await _fresh_lock(db, seed.entity.id)
    assert lock is not None
    assert lock.locked_through == FY_END
    assert lock.close_id == closed.id

    tx_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.entity_id == seed.entity.id)
            )
        ).scalar_one()
    )
    assert tx_count == 0
    assert await _count_close_journals(db, seed.entity.id) == 0
    assert closed.pack_manifest is not None
    assert closed.pack_manifest["prior_close"] is None
    pack_filenames = set(
        (
            await db.execute(
                select(YearEndPackFile.filename).where(
                    YearEndPackFile.close_id == closed.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert "00-README.txt" in pack_filenames
    assert "01-trial-balance.csv" in pack_filenames
    assert "manifest.json" in pack_filenames
    assert "accounts-pack.zip" in pack_filenames

    approval = await _fresh_request(db, closed.approval_request_id)
    assert approval.status == "approved"
    assert approval.approval_mode == "single"
    assert approval.solo_approver is True

    reopened = await YearEndCloseService.reopen_period(
        db, closed.id, owner, "No activity to adjust"
    )
    assert reopened.status == "reopened"
    assert reopened.reversal_journal_id is None
    assert reopened.net_profit_minor == 0
    assert reopened.pack_superseded_at is not None
    assert reopened.reopened_by == owner.id
    zero_reopen = await _audit_events(db, seed.entity.id, action="reopen")
    assert len(zero_reopen) == 1
    assert zero_reopen[0].reason == "No activity to adjust"
    assert zero_reopen[0].details == {"reversal_journal_id": None}
    assert zero_reopen[0].pack_hash == zero_events["close"].pack_hash
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock.locked_through is None
    assert lock.close_id is None
    tx_count = int(
        (
            await db.execute(
                select(func.count())
                .select_from(Transaction)
                .where(Transaction.entity_id == seed.entity.id)
            )
        ).scalar_one()
    )
    assert tx_count == 0


# ---------------------------------------------------------------------------
# 5. Blocking review
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blocking_review(db) -> None:
    owner = await _make_user(db, role="owner")

    # ---- (a) draft transaction dated within the year ----
    seed = await _seed_entity(db, owner)
    await _draft_tx(db, seed.entity, date(2025, 6, 1))
    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    review = await YearEndCloseService.review_period(db, close.id)
    assert review.ok is False
    assert "draft_journals" in {c.key for c in review.blocking}

    with pytest.raises(YearEndBlockedError) as excinfo:
        await YearEndCloseService.close_period(db, close.id, owner)
    assert excinfo.value.status_code == 409
    assert excinfo.value.error_type == "close_blocked"
    assert isinstance(excinfo.value.blockers, list)
    assert any("draft" in blocker.lower() for blocker in excinfo.value.blockers)

    unchanged = await _fresh_close(db, close.id)
    assert unchanged.status == "review"
    assert unchanged.closing_journal_id is None
    assert unchanged.approval_request_id is None
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock is None or lock.locked_through is None
    assert await _count_close_journals(db, seed.entity.id) == 0

    # ---- (b) missing filing period ----
    seed_no_fp = await _seed_entity(db, owner, filing_period=False)
    close_no_fp = await YearEndCloseService.open_period(
        db, seed_no_fp.entity.id, FY_END
    )
    review_no_fp = await YearEndCloseService.review_period(
        db, close_no_fp.id
    )
    assert review_no_fp.ok is False
    assert "filing_period" in {c.key for c in review_no_fp.blocking}

    with pytest.raises(YearEndBlockedError) as excinfo:
        await YearEndCloseService.close_period(db, close_no_fp.id, owner)
    assert excinfo.value.status_code == 409
    assert any(
        "filing period" in blocker.lower()
        for blocker in excinfo.value.blockers
    )
    unchanged_no_fp = await _fresh_close(db, close_no_fp.id)
    assert unchanged_no_fp.status == "review"
    assert unchanged_no_fp.closing_journal_id is None
    assert unchanged_no_fp.approval_request_id is None
    lock_no_fp = await _fresh_lock(db, seed_no_fp.entity.id)
    assert lock_no_fp is None or lock_no_fp.locked_through is None

    # ---- (c) prior-year gap: posted P&L before the year with no closed prior ----
    seed_gap = await _seed_entity(db, owner)
    await _post_tx(
        db,
        seed_gap.entity,
        date(2025, 3, 15),
        [
            (seed_gap.accounts["1200"], 50_000, 0),
            (seed_gap.accounts["4000"], 0, 50_000),
        ],
        description="Prior-year sale",
    )
    close_gap = await YearEndCloseService.open_period(
        db, seed_gap.entity.id, FY_END
    )
    review_gap = await YearEndCloseService.review_period(db, close_gap.id)
    assert review_gap.ok is False
    assert "prior_year" in {c.key for c in review_gap.blocking}

    with pytest.raises(YearEndBlockedError) as excinfo:
        await YearEndCloseService.close_period(db, close_gap.id, owner)
    assert excinfo.value.status_code == 409
    assert any(
        "prior" in blocker.lower() or "before the fiscal year" in blocker.lower()
        for blocker in excinfo.value.blockers
    )
    unchanged_gap = await _fresh_close(db, close_gap.id)
    assert unchanged_gap.status == "review"
    assert unchanged_gap.closing_journal_id is None
    assert unchanged_gap.approval_request_id is None
    lock_gap = await _fresh_lock(db, seed_gap.entity.id)
    assert lock_gap is None or lock_gap.locked_through is None
