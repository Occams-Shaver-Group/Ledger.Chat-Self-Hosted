"""Contract F2 — inventory ledger over real Postgres.

Skipped unless ``MODE_A_TEST_DATABASE_URL`` names the scratch database. The
fixture seeds its own entity/user/accounts and deletes only the rows that
entity owns, so it can share the scratch database with the rest of the suite.

    MODE_A_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test_db \
        python -m pytest tests/integration/test_inventory_pg.py -q

No mocks: the tests drive ``InventoryService`` over the migrated schema with
the real ``TransactionService`` and read the resulting rows and postings with
SQL.  The worked example is the contract's:

    receipt 10 @ 500   -> qty 10, value 5,000   Dr 1200 5,000 / Cr 2000 5,000
    issue   4          -> COGS 2,000            Dr 5000 2,000 / Cr 1200 2,000
    receipt 10 @ 800   -> qty 16, value 11,000  Dr 1200 8,000 / Cr 2000 8,000
    issue   16         -> COGS 11,000           Dr 5000 11,000 / Cr 1200 11,000
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.models.account import Account
from src.models.entity import Entity
from src.models.inventory import InventoryItem, InventoryMovement
from src.models.user import User
from src.services.inventory_service import InventoryError, InventoryService
from src.validators.inventory import InventoryItemCreate, InventoryMovementCreate

URL = os.environ.get("MODE_A_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL,
    reason="MODE_A_TEST_DATABASE_URL is not set (needs the scratch Postgres)",
)

API_ROOT = Path(__file__).resolve().parents[2]

D1 = date(2026, 7, 1)
D2 = date(2026, 7, 2)
D3 = date(2026, 7, 3)
D4 = date(2026, 7, 4)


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
        text("delete from inventory_movements where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from inventory_items where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from transactions where entity_id = :entity_id"),
        params,
    )
    await db.execute(
        text("delete from accounts where entity_id = :entity_id"), params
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
        session.info["inventory_entities"] = []
        session.info["inventory_users"] = []
        yield session
        await session.rollback()
        for entity_id in reversed(session.info["inventory_entities"]):
            await _cleanup_entity(session, entity_id)
        for user_id in session.info["inventory_users"]:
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
    suffix = uuid.uuid4().hex[:10]
    user = User(
        id=uuid.uuid4(),
        email=f"inventory-{suffix}@example.com",
        hashed_password="x",
        display_name="Inventory Owner",
        role="owner",
        is_active=True,
    )
    db.add(user)
    db.info["inventory_users"].append(user.id)
    await db.flush()

    entity = Entity(
        id=uuid.uuid4(),
        name=f"Inventory {suffix} Ltd",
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
    db.info["inventory_entities"].append(entity.id)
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
        "1000": account("1000", "Bank Current Account", "Asset", "Bank"),
        "1200": account("1200", "Stock", "Asset", "CurrentAsset"),
        "2000": account(
            "2000", "Trade Creditors", "Liability", "CurrentLiability"
        ),
        "5000": account("5000", "Cost of Sales", "Expense", "DirectCost"),
    }
    await db.commit()
    return SimpleNamespace(
        user=user,
        entity=entity,
        accounts=accounts,
    )


async def _create_item(db, seed, *, sku="WIDGET", name="Widget") -> InventoryItem:
    return await InventoryService.create_item(
        db,
        InventoryItemCreate(sku=sku, name=name),
        entity_id=seed.entity.id,
        actor_id=seed.user.id,
    )


def _receipt(quantity: str, unit_cost: int, key: uuid.UUID, day: date):
    return InventoryMovementCreate(
        kind="receipt",
        quantity=Decimal(quantity),
        unit_cost_minor=unit_cost,
        movement_date=day,
        idempotency_key=key,
    )


def _issue(quantity: str, key: uuid.UUID, day: date):
    return InventoryMovementCreate(
        kind="issue",
        quantity=Decimal(quantity),
        movement_date=day,
        idempotency_key=key,
    )


async def _journal(db, transaction_id: uuid.UUID):
    """Return (status, description, legs) for one posted journal."""
    tx_row = (
        await db.execute(
            text(
                "select status, description from transactions where id = :tx"
            ),
            {"tx": transaction_id},
        )
    ).first()
    assert tx_row is not None
    legs = (
        await db.execute(
            text(
                "select a.code, p.debit_amount, p.credit_amount "
                "from postings p join accounts a on a.id = p.account_id "
                "where p.transaction_id = :tx"
            ),
            {"tx": transaction_id},
        )
    ).all()
    return tx_row[0], tx_row[1], [
        (row[0], int(row[1]), int(row[2])) for row in legs
    ]


async def _assert_balanced(
    db,
    transaction_id: uuid.UUID,
    expected_legs: list[tuple[str, int, int]],
):
    status, description, legs = await _journal(db, transaction_id)
    assert status == "posted"
    assert len(legs) == 2
    assert sorted(legs) == sorted(expected_legs)
    debits = sum(debit for _, debit, _ in legs)
    credits = sum(credit for _, _, credit in legs)
    assert debits == credits
    assert debits > 0
    return description, debits


async def _count(db, sql: str, **params) -> int:
    return int(
        (await db.execute(text(sql), params)).scalar_one()
    )


# ---------------------------------------------------------------------------
# 1. The worked example end to end
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worked_example_receipts_issues_and_cogs_journals(db) -> None:
    seed = await _seed(db)
    item = await _create_item(db, seed)
    assert item.quantity_on_hand == 0
    assert item.value_on_hand_minor == 0

    # ---- Receipt 10 @ 500 ----
    k1 = uuid.uuid4()
    receipt1, reused = await InventoryService.record_movement(
        db,
        item.id,
        _receipt("10", 500, k1, D1),
        entity_id=seed.entity.id,
        actor_id=seed.user.id,
    )
    assert reused is False
    assert receipt1.kind == "receipt"
    assert receipt1.value_minor == 5000
    assert receipt1.unit_cost_minor == 500
    assert receipt1.quantity_after == 10
    assert receipt1.value_after_minor == 5000
    assert receipt1.offset_account_code == "2000"
    assert receipt1.transaction_id is not None
    description, _ = await _assert_balanced(
        db,
        receipt1.transaction_id,
        [("1200", 5000, 0), ("2000", 0, 5000)],
    )
    assert description == "Inventory receipt WIDGET x 10 @ 5.00"
    await db.refresh(item)
    assert item.quantity_on_hand == 10
    assert item.value_on_hand_minor == 5000

    # ---- Issue 4 -> COGS 2,000 ----
    k2 = uuid.uuid4()
    issue1, reused = await InventoryService.record_movement(
        db,
        item.id,
        _issue("4", k2, D2),
        entity_id=seed.entity.id,
        actor_id=seed.user.id,
    )
    assert reused is False
    assert issue1.kind == "issue"
    assert issue1.value_minor == 2000
    assert issue1.unit_cost_minor == 500
    assert issue1.quantity_after == 6
    assert issue1.value_after_minor == 3000
    assert issue1.offset_account_code == "5000"
    description, _ = await _assert_balanced(
        db,
        issue1.transaction_id,
        [("5000", 2000, 0), ("1200", 0, 2000)],
    )
    assert description == "Inventory issue (COGS) WIDGET x 4"
    await db.refresh(item)
    assert item.quantity_on_hand == 6
    assert item.value_on_hand_minor == 3000

    # ---- Receipt 10 @ 800 -> qty 16, value 11,000 ----
    k3 = uuid.uuid4()
    receipt2, reused = await InventoryService.record_movement(
        db,
        item.id,
        _receipt("10", 800, k3, D3),
        entity_id=seed.entity.id,
        actor_id=seed.user.id,
    )
    assert reused is False
    assert receipt2.value_minor == 8000
    assert receipt2.quantity_after == 16
    assert receipt2.value_after_minor == 11000
    await _assert_balanced(
        db,
        receipt2.transaction_id,
        [("1200", 8000, 0), ("2000", 0, 8000)],
    )
    await db.refresh(item)
    assert item.quantity_on_hand == 16
    assert item.value_on_hand_minor == 11000

    # ---- Issue 16 -> full issue takes exactly 11,000, zeroes the item ----
    k4 = uuid.uuid4()
    issue2, reused = await InventoryService.record_movement(
        db,
        item.id,
        _issue("16", k4, D4),
        entity_id=seed.entity.id,
        actor_id=seed.user.id,
    )
    assert reused is False
    assert issue2.value_minor == 11000
    # 11,000 / 16 = 687.5 -> ROUND_HALF_UP = 688.
    assert issue2.unit_cost_minor == 688
    assert issue2.quantity_after == 0
    assert issue2.value_after_minor == 0
    assert issue2.offset_account_code == "5000"
    description, _ = await _assert_balanced(
        db,
        issue2.transaction_id,
        [("5000", 11000, 0), ("1200", 0, 11000)],
    )
    assert description == "Inventory issue (COGS) WIDGET x 16"
    await db.refresh(item)
    assert item.quantity_on_hand == 0
    assert item.value_on_hand_minor == 0

    # ---- One transaction per movement, all linked; nothing negative ----
    movement_rows = (
        await db.execute(
            text(
                "select id, transaction_id from inventory_movements "
                "where entity_id = :entity_id"
            ),
            {"entity_id": seed.entity.id},
        )
    ).all()
    assert len(movement_rows) == 4
    assert all(row[1] is not None for row in movement_rows)
    tx_ids = [row[1] for row in movement_rows]
    assert len(set(tx_ids)) == 4
    assert (
        await _count(
            db,
            "select count(*) from transactions where entity_id = :entity_id",
            entity_id=seed.entity.id,
        )
        == 4
    )
    assert (
        await _count(
            db,
            "select count(*) from inventory_items where entity_id = :entity_id "
            "and (quantity_on_hand < 0 or value_on_hand_minor < 0)",
            entity_id=seed.entity.id,
        )
        == 0
    )


# ---------------------------------------------------------------------------
# 2. Idempotent replay and conflict
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotent_replay_posts_nothing_and_conflict_refused(db) -> None:
    seed = await _seed(db)
    item = await _create_item(db, seed)
    key = uuid.uuid4()
    payload = _receipt("10", 500, key, D1)
    first, reused = await InventoryService.record_movement(
        db, item.id, payload, entity_id=seed.entity.id, actor_id=seed.user.id
    )
    assert reused is False
    assert await _count(
        db,
        "select count(*) from transactions where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1

    replay, reused = await InventoryService.record_movement(
        db, item.id, payload, entity_id=seed.entity.id, actor_id=seed.user.id
    )
    assert reused is True
    assert replay.id == first.id
    assert replay.transaction_id == first.transaction_id
    await db.refresh(item)
    assert item.quantity_on_hand == 10
    assert item.value_on_hand_minor == 5000
    assert await _count(
        db,
        "select count(*) from inventory_movements where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1
    assert await _count(
        db,
        "select count(*) from transactions where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1

    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            _receipt("11", 500, key, D1),
            entity_id=seed.entity.id,
            actor_id=seed.user.id,
        )
    assert exc.value.error_type == "inventory_idempotency_conflict"
    assert exc.value.status_code == 409
    await db.refresh(item)
    assert item.quantity_on_hand == 10
    assert item.value_on_hand_minor == 5000
    assert await _count(
        db,
        "select count(*) from transactions where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1
    assert await _count(
        db,
        "select count(*) from inventory_movements where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1


# ---------------------------------------------------------------------------
# 3. Oversell rolls back without an orphan journal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_oversell_refused_rolls_back_journal_and_stock(db) -> None:
    seed = await _seed(db)
    item = await _create_item(db, seed)
    receipt, _ = await InventoryService.record_movement(
        db,
        item.id,
        _receipt("5", 100, uuid.uuid4(), D1),
        entity_id=seed.entity.id,
        actor_id=seed.user.id,
    )
    assert receipt.value_minor == 500

    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            _issue("6", uuid.uuid4(), D2),
            entity_id=seed.entity.id,
            actor_id=seed.user.id,
        )
    assert exc.value.error_type == "inventory_insufficient_stock"
    assert exc.value.status_code == 409
    assert exc.value.details == {"available": "5", "requested": "6"}

    await db.refresh(item)
    assert item.quantity_on_hand == 5
    assert item.value_on_hand_minor == 500
    assert await _count(
        db,
        "select count(*) from inventory_movements where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1
    assert await _count(
        db,
        "select count(*) from transactions where entity_id = :entity_id",
        entity_id=seed.entity.id,
    ) == 1
    assert await _count(
        db,
        "select count(*) from transactions where entity_id = :entity_id "
        "and status = 'draft'",
        entity_id=seed.entity.id,
    ) == 0


# ---------------------------------------------------------------------------
# 4. Migration 065 head and downgrade/upgrade round-trip
# ---------------------------------------------------------------------------


def _run_alembic(*args: str) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=str(API_ROOT),
        env={**os.environ, "DATABASE_URL": URL},
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"


@pytest.mark.asyncio
async def test_migration_head_is_065_and_downgrade_upgrade_round_trips(
    db,
) -> None:
    version = (
        await db.execute(text("select version_num from alembic_version"))
    ).scalar_one()
    assert version == "065"

    constraints = {
        row[0]
        for row in (
            await db.execute(
                text(
                    "select constraint_name from information_schema.table_constraints "
                    "where table_name in ('inventory_items', 'inventory_movements')"
                )
            )
        ).all()
    }
    assert {
        "uq_inventory_items_entity_sku",
        "uq_inventory_movements_entity_idempotency",
        "ck_inventory_items_quantity_non_negative",
        "ck_inventory_items_value_non_negative",
        "ck_inventory_movements_kind",
        "ck_inventory_movements_quantity_positive",
        "ck_inventory_movements_value_positive",
    } <= constraints

    await db.rollback()
    await asyncio.to_thread(_run_alembic, "downgrade", "064")
    try:
        for table in ("inventory_items", "inventory_movements"):
            gone = (
                await db.execute(
                    text(f"select to_regclass('public.{table}')")
                )
            ).scalar_one()
            assert gone is None
        version = (
            await db.execute(text("select version_num from alembic_version"))
        ).scalar_one()
        assert version == "064"
    finally:
        await db.rollback()
        await asyncio.to_thread(_run_alembic, "upgrade", "head")

    version = (
        await db.execute(text("select version_num from alembic_version"))
    ).scalar_one()
    assert version == "065"
    for table in ("inventory_items", "inventory_movements"):
        back = (
            await db.execute(
                text(f"select to_regclass('public.{table}')")
            )
        ).scalar_one()
        assert back == table
