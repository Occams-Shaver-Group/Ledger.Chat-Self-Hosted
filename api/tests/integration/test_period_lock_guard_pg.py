"""Period-lock guards in post_transaction / reverse_transaction on REAL Postgres.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database.
Each test seeds its own users/entities/accounts; the fixture deletes only
those rows (and restores ``ApprovalSettings``) afterwards.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_period_lock_guard_pg.py -q
"""

from __future__ import annotations

import os
import uuid
from datetime import date

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.transaction import Posting, Transaction
from src.models.year_end import PeriodLock
from src.services.period_lock_service import PeriodClosedError
from src.services.transaction_service import TransactionService
from src.services.year_end_close_service import YearEndCloseService
from tests.integration.test_year_end_close_pg import (
    FY_END,
    _cleanup_entity,
    _cleanup_user,
    _fresh_lock,
    _make_user,
    _post_tx,
    _seed_entity,
    _seed_revenue_and_expense,
)

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)


# ---------------------------------------------------------------------------
# Fixture — per-test session, owned rows cleaned, settings restored
# ---------------------------------------------------------------------------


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
# Helpers
# ---------------------------------------------------------------------------


async def _draft_with_lines(
    db,
    entity,
    effective_date: date | None,
    lines: list[tuple],
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        entity_id=entity.id,
        description="Period guard draft",
        status="draft",
        effective_date=effective_date,
        currency=entity.currency,
        total_amount=sum(debit for _, debit, _ in lines),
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
                description="Period guard line",
            )
        )
    await db.commit()
    return tx


async def _close_year(db, seed, owner):
    close = await YearEndCloseService.open_period(db, seed.entity.id, FY_END)
    return await YearEndCloseService.close_period(db, close.id, owner)


# ---------------------------------------------------------------------------
# 1 / 2 / 6. Locked post refused, open period posts, close journal posted
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_locked_period_refuses_post_and_open_period_posts(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    await _seed_revenue_and_expense(db, seed)

    closed = await _close_year(db, seed, owner)
    assert closed.status == "closed"
    assert closed.closing_journal_id is not None

    # 6. Close-authorised posting of the closing journal succeeded.
    closing_tx = await db.get(Transaction, closed.closing_journal_id)
    assert closing_tx is not None
    assert closing_tx.status == "posted"

    # 1. A draft dated inside the closed year is refused and stays draft.
    draft = await _draft_with_lines(
        db,
        seed.entity,
        date(2026, 2, 15),
        [
            (seed.accounts["1200"], 5_000, 0),
            (seed.accounts["4000"], 0, 5_000),
        ],
    )
    with pytest.raises(PeriodClosedError) as excinfo:
        await TransactionService.post_transaction(
            db, draft.id, mirror=False
        )
    err = excinfo.value
    assert err.status_code == 409
    assert err.error_type == "period_closed"
    assert err.locked_through == date(2026, 3, 31)

    await db.refresh(draft)
    assert draft.status == "draft"
    assert draft.reference is None

    # 2. A draft dated after the locked year posts normally.
    open_draft = await _draft_with_lines(
        db,
        seed.entity,
        date(2026, 4, 1),
        [
            (seed.accounts["1200"], 7_000, 0),
            (seed.accounts["4000"], 0, 7_000),
        ],
    )
    posted = await TransactionService.post_transaction(
        db, open_draft.id, mirror=False
    )
    assert posted.status == "posted"
    assert posted.reference is not None
    assert posted.reference.startswith("JE-2026-")


# ---------------------------------------------------------------------------
# 3. Reversal: locked date refused, after-lock succeeds, reopen authorised
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_locked_period_refuses_reversal_and_allows_after_lock(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    await _seed_revenue_and_expense(db, seed)
    original = await _post_tx(
        db,
        seed.entity,
        date(2025, 6, 15),
        [
            (seed.accounts["1200"], 100_000, 0),
            (seed.accounts["4000"], 0, 100_000),
        ],
        description="Pre-close sale",
    )

    closed = await _close_year(db, seed, owner)

    # Reversal dated inside the locked year is refused.
    with pytest.raises(PeriodClosedError) as excinfo:
        await TransactionService.reverse_transaction(
            db,
            original.id,
            effective_date=date(2026, 2, 1),
            mirror=False,
        )
    assert excinfo.value.locked_through == date(2026, 3, 31)
    await db.refresh(original)
    assert original.status == "posted"

    # Reversal dated after the lock succeeds.
    reversing = await TransactionService.reverse_transaction(
        db,
        original.id,
        effective_date=date(2026, 4, 1),
        mirror=False,
    )
    assert reversing.status == "posted"
    assert reversing.effective_date == date(2026, 4, 1)
    await db.refresh(original)
    assert original.status == "reversed"

    # Close-authorised reversal through reopen_period succeeds.
    reopened = await YearEndCloseService.reopen_period(
        db, closed.id, owner, "period guard test reopen"
    )
    assert reopened.status == "reopened"
    assert reopened.reversal_journal_id is not None
    reversal_tx = await db.get(Transaction, reopened.reversal_journal_id)
    assert reversal_tx is not None
    assert reversal_tx.status == "posted"
    assert reversal_tx.effective_date == FY_END
    lock = await _fresh_lock(db, seed.entity.id)
    assert lock is not None
    assert lock.locked_through is None


# ---------------------------------------------------------------------------
# 4. Wrong close_id does not bypass the lock
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_wrong_close_id_does_not_bypass_lock(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    await _seed_revenue_and_expense(db, seed)
    closed = await _close_year(db, seed, owner)
    wrong_close_id = uuid.uuid4()

    draft = await _draft_with_lines(
        db,
        seed.entity,
        date(2026, 2, 15),
        [
            (seed.accounts["1200"], 5_000, 0),
            (seed.accounts["4000"], 0, 5_000),
        ],
    )
    with pytest.raises(PeriodClosedError):
        await TransactionService.post_transaction(
            db,
            draft.id,
            close_id=wrong_close_id,
            mirror=False,
        )
    await db.refresh(draft)
    assert draft.status == "draft"

    with pytest.raises(PeriodClosedError):
        await TransactionService.reverse_transaction(
            db,
            closed.closing_journal_id,
            effective_date=date(2026, 2, 1),
            close_id=wrong_close_id,
            mirror=False,
        )
    closing_tx = await db.get(Transaction, closed.closing_journal_id)
    assert closing_tx.status == "posted"


# ---------------------------------------------------------------------------
# 5. NULL effective_date falls back to date.today()
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_null_effective_date_uses_today_against_lock(db) -> None:
    owner = await _make_user(db, role="owner")
    seed = await _seed_entity(db, owner)
    db.add(
        PeriodLock(entity_id=seed.entity.id, locked_through=date.today())
    )
    await db.commit()

    draft = await _draft_with_lines(
        db,
        seed.entity,
        None,
        [
            (seed.accounts["1200"], 5_000, 0),
            (seed.accounts["4000"], 0, 5_000),
        ],
    )
    with pytest.raises(PeriodClosedError) as excinfo:
        await TransactionService.post_transaction(
            db, draft.id, mirror=False
        )
    assert excinfo.value.locked_through == date.today()
    await db.refresh(draft)
    assert draft.status == "draft"
