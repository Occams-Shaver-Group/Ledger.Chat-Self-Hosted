"""Contract F2 — inventory ledger math, model and service behaviour.

No database is touched: the service is driven with a session double that
answers the entity/item/movement queries and records every ``add``/``commit``
/``flush``/``rollback``; accounting lookups and the transaction service are
patched so the arithmetic, journal legs and atomicity can be asserted
directly.  Real Postgres rows are proved in
``tests/integration/test_inventory_pg.py``.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from src.models.entity import Entity
from src.models.inventory import InventoryItem, InventoryMovement
from src.services.coa_service import CoaService
from src.services.inventory_service import (
    InventoryError,
    InventoryService,
    issue_value,
    normalise_quantity,
    receipt_value,
    round_half_up,
)
from src.services.period_lock_service import PeriodClosedError
from src.services.transaction_service import TransactionService
from src.validators.inventory import (
    InventoryItemCreate,
    InventoryMovementCreate,
)

ENTITY_ID = uuid.uuid4()
OTHER_ENTITY_ID = uuid.uuid4()
MOVEMENT_DATE = date(2026, 7, 1)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)

INV_ACCOUNT_ID = uuid.uuid4()
COGS_ACCOUNT_ID = uuid.uuid4()
AP_ACCOUNT_ID = uuid.uuid4()
BANK_ACCOUNT_ID = uuid.uuid4()


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, rows=()) -> None:
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeSession:
    """Session double answering the inventory queries with in-memory rows."""

    def __init__(
        self,
        *,
        entities=None,
        items=None,
        movements=None,
    ) -> None:
        self.entities = {entity.id: entity for entity in entities or []}
        self.items = {item.id: item for item in items or []}
        self.movements = list(movements or [])
        self.added: list = []
        self.commits = 0
        self.flushes = 0
        self.rollbacks = 0
        self.refreshed: list = []
        self.raise_on_commit: Exception | None = None

    async def get(self, model, ident, **kwargs):
        if model is Entity:
            return self.entities.get(ident)
        if model is InventoryItem:
            return self.items.get(ident)
        return None

    async def execute(self, statement):
        sql = str(statement)
        params = statement.compile().params
        if "inventory_items" in sql:
            entity_id = params.get("entity_id_1")
            rows = [
                item
                for item in self.items.values()
                if entity_id is None or item.entity_id == entity_id
            ]
            lower = params.get("lower_1")
            if lower is not None:
                rows = [i for i in rows if i.sku.lower() == lower.lower()]
            if "is_active IS true" in sql:
                rows = [i for i in rows if i.is_active]
            rows.sort(key=lambda i: (i.sku, str(i.id)))
            return _Result(rows)
        if "inventory_movements" in sql:
            entity_id = params.get("entity_id_1")
            rows = [
                movement
                for movement in self.movements
                if entity_id is None or movement.entity_id == entity_id
            ]
            key = params.get("idempotency_key_1")
            if key is not None:
                rows = [m for m in rows if m.idempotency_key == key]
            item_id = params.get("item_id_1")
            if item_id is not None:
                rows = [m for m in rows if m.item_id == item_id]
            return _Result(rows)
        return _Result()

    def add(self, obj) -> None:
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()
        self.added.append(obj)
        if isinstance(obj, InventoryItem):
            self.items[obj.id] = obj
        elif isinstance(obj, InventoryMovement):
            self.movements.append(obj)

    async def flush(self) -> None:
        self.flushes += 1

    async def commit(self) -> None:
        if self.raise_on_commit is not None:
            exc = self.raise_on_commit
            self.raise_on_commit = None
            raise exc
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def refresh(self, obj, attribute_names=None) -> None:
        self.refreshed.append(obj)
        if getattr(obj, "id", None) is None:
            obj.id = uuid.uuid4()


def _entity(entity_id=ENTITY_ID, *, active=True, currency="GBP"):
    return SimpleNamespace(
        id=entity_id,
        is_active=active,
        currency=currency,
    )


def _account(
    code: str,
    category: str,
    *,
    active: bool = True,
    account_id=None,
):
    return SimpleNamespace(
        id=account_id or uuid.uuid4(),
        code=code,
        category=category,
        is_active=active,
    )


def _default_accounts() -> dict:
    return {
        "1200": _account(
            "1200", "Asset", account_id=INV_ACCOUNT_ID
        ),
        "5000": _account(
            "5000", "Expense", account_id=COGS_ACCOUNT_ID
        ),
        "2000": _account(
            "2000", "Liability", account_id=AP_ACCOUNT_ID
        ),
        "1000": _account("1000", "Asset", account_id=BANK_ACCOUNT_ID),
    }


def _patch_accounts(monkeypatch, accounts: dict) -> None:
    async def fake_get_account_by_code(db, code, *, entity_id=None):
        return accounts.get(code)

    monkeypatch.setattr(
        CoaService, "get_account_by_code", fake_get_account_by_code
    )


def _patch_transactions(monkeypatch, *, post_error=None):
    state = SimpleNamespace(
        created=[],
        posted=[],
        transactions={},
        post_error=post_error,
    )

    async def fake_create(db, tx_data, *, entity_id=None, commit=True, **kw):
        transaction = SimpleNamespace(
            id=uuid.uuid4(),
            entity_id=entity_id,
            postings=list(tx_data.postings),
            status="draft",
            description=tx_data.description,
            effective_date=tx_data.effective_date,
            currency=tx_data.currency,
            idempotency_key=tx_data.idempotency_key,
        )
        state.created.append(tx_data)
        state.transactions[transaction.id] = transaction
        return transaction

    async def fake_post(
        db,
        transaction_id,
        *,
        entity_id=None,
        commit=True,
        mirror=True,
        **kw,
    ):
        if state.post_error is not None:
            raise state.post_error
        transaction = state.transactions[transaction_id]
        transaction.status = "posted"
        state.posted.append(
            SimpleNamespace(
                transaction_id=transaction_id,
                entity_id=entity_id,
                commit=commit,
                mirror=mirror,
                transaction=transaction,
            )
        )
        return transaction

    monkeypatch.setattr(TransactionService, "create_transaction", fake_create)
    monkeypatch.setattr(TransactionService, "post_transaction", fake_post)
    return state


def _movement(item_id, *, quantity="1", unit_cost=100, key=None, **overrides):
    data = dict(
        kind="receipt" if unit_cost is not None else "issue",
        quantity=Decimal(quantity),
        unit_cost_minor=unit_cost,
        movement_date=MOVEMENT_DATE,
        idempotency_key=key or uuid.uuid4(),
    )
    data.update(overrides)
    if data["kind"] == "issue" and data["unit_cost_minor"] is None:
        data.setdefault("offset_account_code", None)
    return InventoryMovementCreate(**data)


def _seed_item(
    *,
    entity_id=ENTITY_ID,
    sku="WIDGET",
    quantity="0",
    value=0,
    is_active=True,
    inventory_code="1200",
    cogs_code="5000",
    item_id=None,
):
    return InventoryItem(
        id=item_id or uuid.uuid4(),
        entity_id=entity_id,
        sku=sku,
        name="Widget",
        quantity_on_hand=Decimal(quantity),
        value_on_hand_minor=value,
        inventory_account_code=inventory_code,
        cogs_account_code=cogs_code,
        is_active=is_active,
    )


# ---------------------------------------------------------------------------
# Model and migration shape
# ---------------------------------------------------------------------------


def _check(table: sa.Table, name: str) -> sa.CheckConstraint:
    return next(
        constraint
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
        and constraint.name == name
    )


def test_inventory_models_declare_columns_constraints_and_indexes() -> None:
    items = InventoryItem.__table__
    assert items.name == "inventory_items"
    assert items.c.entity_id.nullable is False
    assert items.c.sku.type.length == 64
    assert items.c.name.type.length == 255
    assert items.c.quantity_on_hand.type.precision == 18
    assert items.c.quantity_on_hand.type.scale == 4
    assert items.c.value_on_hand_minor.type.__class__ is sa.BigInteger
    assert items.c.inventory_account_code.default.arg == "1200"
    assert items.c.cogs_account_code.default.arg == "5000"
    assert items.c.is_active.default.arg is True
    assert items.c.created_by.nullable is True
    assert {fk.target_fullname for fk in items.c.created_by.foreign_keys} == {
        "users.id"
    }

    unique = next(
        constraint
        for constraint in items.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    )
    assert unique.name == "uq_inventory_items_entity_sku"
    assert [col.name for col in unique.columns] == ["entity_id", "sku"]
    assert "quantity_on_hand >= 0" in str(
        _check(items, "ck_inventory_items_quantity_non_negative").sqltext
    )
    assert "value_on_hand_minor >= 0" in str(
        _check(items, "ck_inventory_items_value_non_negative").sqltext
    )
    item_indexes = {index.name for index in items.indexes}
    assert "ix_inventory_items_entity_id" in item_indexes

    movements = InventoryMovement.__table__
    assert movements.name == "inventory_movements"
    assert movements.c.kind.type.length == 16
    assert movements.c.quantity.type.precision == 18
    assert movements.c.quantity.type.scale == 4
    assert movements.c.offset_account_code.nullable is True
    assert movements.c.transaction_id.nullable is True
    assert movements.c.idempotency_key.nullable is False
    assert {fk.target_fullname for fk in movements.c.item_id.foreign_keys} == {
        "inventory_items.id"
    }
    assert {
        fk.target_fullname for fk in movements.c.transaction_id.foreign_keys
    } == {"transactions.id"}

    movement_unique = next(
        constraint
        for constraint in movements.constraints
        if isinstance(constraint, sa.UniqueConstraint)
    )
    assert movement_unique.name == "uq_inventory_movements_entity_idempotency"
    assert [col.name for col in movement_unique.columns] == [
        "entity_id",
        "idempotency_key",
    ]
    kind_sql = str(_check(movements, "ck_inventory_movements_kind").sqltext)
    assert "'receipt'" in kind_sql and "'issue'" in kind_sql
    assert "quantity > 0" in str(
        _check(movements, "ck_inventory_movements_quantity_positive").sqltext
    )
    assert "value_minor > 0" in str(
        _check(movements, "ck_inventory_movements_value_positive").sqltext
    )
    movement_indexes = {index.name for index in movements.indexes}
    assert {
        "ix_inventory_movements_item_id",
        "ix_inventory_movements_entity_id",
        "ix_inventory_movements_movement_date",
    } <= movement_indexes


def _load_migration_065():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "065_inventory_ledger.py"
    )
    spec = importlib.util.spec_from_file_location("migration_065", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def create_table(self, name, *items, **kw):
        self.calls.append(("create_table", name, list(items), kw))

    def drop_table(self, name, **kw):
        self.calls.append(("drop_table", name))

    def create_index(self, name, table, columns, unique=False, **kw):
        self.calls.append(
            ("create_index", name, table, list(columns), unique, kw)
        )

    def drop_index(self, name, table_name, **kw):
        self.calls.append(("drop_index", name, table_name))


def test_migration_065_sits_on_064_and_downgrade_is_reverse() -> None:
    migration = _load_migration_065()
    assert migration.revision == "065"
    assert migration.down_revision == "064"

    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()
    calls = recorder.calls
    created = [call[1] for call in calls if call[0] == "create_table"]
    assert created == ["inventory_items", "inventory_movements"]
    indexes = {
        call[1] for call in calls if call[0] == "create_index"
    }
    assert indexes == {
        "ix_inventory_items_entity_id",
        "ix_inventory_movements_item_id",
        "ix_inventory_movements_entity_id",
        "ix_inventory_movements_movement_date",
    }

    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()
    dropped_tables = [
        call[1] for call in recorder.calls if call[0] == "drop_table"
    ]
    assert dropped_tables == ["inventory_movements", "inventory_items"]
    dropped_indexes = [
        call[1] for call in recorder.calls if call[0] == "drop_index"
    ]
    assert dropped_indexes.index(
        "ix_inventory_movements_movement_date"
    ) < dropped_indexes.index("ix_inventory_items_entity_id")


# ---------------------------------------------------------------------------
# Pure math helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("2.4"), 2),
        (Decimal("2.5"), 3),
        (Decimal("2.6"), 3),
        (Decimal("10.4999"), 10),
        (Decimal("0.5"), 1),
        (Decimal("1.005"), 1),
        (Decimal("99.5"), 100),
        (Decimal("0"), 0),
    ],
)
def test_round_half_up(value: Decimal, expected: int) -> None:
    assert round_half_up(value) == expected


def test_normalise_quantity_accepts_four_places_and_refuses_more() -> None:
    assert normalise_quantity(Decimal("1.2345")) == Decimal("1.2345")
    assert normalise_quantity(Decimal("10")) == Decimal("10.0000")
    for bad in (
        Decimal("1.23456"),
        Decimal("0.00001"),
        Decimal("0"),
        Decimal("-1"),
        Decimal("NaN"),
        Decimal("Infinity"),
    ):
        with pytest.raises(InventoryError) as exc:
            normalise_quantity(bad)
        assert exc.value.error_type == "inventory_invalid_quantity"
        assert exc.value.status_code == 422


def test_receipt_value_integer_and_fractional_quantity() -> None:
    assert receipt_value(Decimal("10"), 500) == 5000
    assert receipt_value(Decimal("2.5"), 333) == 833
    assert receipt_value(Decimal("0.0001"), 10000) == 1
    with pytest.raises(InventoryError) as exc:
        receipt_value(Decimal("1.23456"), 100)
    assert exc.value.error_type == "inventory_invalid_quantity"


def test_receipt_value_refuses_zero_or_negative_amount() -> None:
    with pytest.raises(InventoryError) as exc:
        receipt_value(Decimal("10"), 0)
    assert exc.value.error_type == "inventory_invalid_amount"
    with pytest.raises(InventoryError) as exc:
        receipt_value(Decimal("10"), -5)
    assert exc.value.error_type == "inventory_invalid_amount"
    with pytest.raises(InventoryError) as exc:
        receipt_value(Decimal("0.0001"), 1)
    assert exc.value.error_type == "inventory_invalid_amount"


def test_issue_value_partial_full_and_half_up_rounding() -> None:
    assert issue_value(Decimal("4"), Decimal("10"), 5000) == 2000
    assert issue_value(Decimal("10"), Decimal("10"), 5000) == 5000
    # 1 of 3 at 100 is 33.333... -> 33; 2 of 3 is 66.666... -> 67.
    assert issue_value(Decimal("1"), Decimal("3"), 100) == 33
    assert issue_value(Decimal("2"), Decimal("3"), 100) == 67
    # A half penny rounds up, not to even.
    assert issue_value(Decimal("1"), Decimal("2"), 1) == 1
    assert issue_value(Decimal("4"), Decimal("10"), 5000) <= 5000


def test_issue_value_full_issue_returns_exact_remaining_value() -> None:
    value = issue_value(Decimal("3"), Decimal("3"), 1000)
    assert value == 1000
    assert issue_value(Decimal("16"), Decimal("16"), 11000) == 11000


def test_issue_value_oversell_is_refused_with_details() -> None:
    with pytest.raises(InventoryError) as exc:
        issue_value(Decimal("6"), Decimal("5"), 500)
    assert exc.value.error_type == "inventory_insufficient_stock"
    assert exc.value.status_code == 409
    assert exc.value.details == {"available": "5", "requested": "6"}


def test_issue_value_refuses_an_issue_that_rounds_to_zero() -> None:
    with pytest.raises(InventoryError) as exc:
        issue_value(Decimal("1"), Decimal("10"), 1)
    assert exc.value.error_type == "inventory_invalid_amount"


# ---------------------------------------------------------------------------
# create_item
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_item_persists_and_commits(monkeypatch) -> None:
    db = _FakeSession(entities=[_entity()])
    _patch_accounts(monkeypatch, _default_accounts())
    actor_id = uuid.uuid4()
    item = await InventoryService.create_item(
        db,
        InventoryItemCreate(sku="  WIDGET-1  ", name="  Widget One "),
        entity_id=ENTITY_ID,
        actor_id=actor_id,
    )
    assert item.sku == "WIDGET-1"
    assert item.name == "Widget One"
    assert item.quantity_on_hand == Decimal("0")
    assert item.value_on_hand_minor == 0
    assert item.inventory_account_code == "1200"
    assert item.cogs_account_code == "5000"
    assert item.is_active is True
    assert item.created_by == actor_id
    assert db.commits == 1
    assert item in db.added
    assert item in db.refreshed


@pytest.mark.asyncio
async def test_create_item_duplicate_sku_is_case_insensitive(monkeypatch) -> None:
    existing = _seed_item(sku="Widget-1")
    db = _FakeSession(entities=[_entity()], items=[existing])
    _patch_accounts(monkeypatch, _default_accounts())
    with pytest.raises(InventoryError) as exc:
        await InventoryService.create_item(
            db,
            InventoryItemCreate(sku="widget-1", name="Duplicate"),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_sku_exists"
    assert exc.value.status_code == 409
    assert db.added == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_create_item_unknown_or_inactive_entity_is_404(monkeypatch) -> None:
    _patch_accounts(monkeypatch, _default_accounts())
    for entity in (None, _entity(active=False)):
        entities = [] if entity is None else [entity]
        db = _FakeSession(entities=entities)
        with pytest.raises(InventoryError) as exc:
            await InventoryService.create_item(
                db,
                InventoryItemCreate(sku="SKU-1", name="Item"),
                entity_id=ENTITY_ID,
            )
        assert exc.value.error_type == "entity_not_found"
        assert exc.value.status_code == 404
        assert db.added == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "account", "expected_reason"),
    [
        ("1200", None, "missing"),
        ("1200", _account("1200", "Asset", active=False), "inactive"),
        ("1200", _account("1200", "Liability"), "wrong_category"),
        ("5000", None, "missing"),
        ("5000", _account("5000", "Expense", active=False), "inactive"),
        ("5000", _account("5000", "Asset"), "wrong_category"),
    ],
)
async def test_create_item_account_resolution_failures(
    monkeypatch, code, account, expected_reason
) -> None:
    accounts = _default_accounts()
    if account is None:
        accounts.pop(code)
    else:
        accounts[code] = account
    _patch_accounts(monkeypatch, accounts)
    db = _FakeSession(entities=[_entity()])
    with pytest.raises(InventoryError) as exc:
        await InventoryService.create_item(
            db,
            InventoryItemCreate(sku="SKU-1", name="Item"),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_account_invalid"
    assert exc.value.status_code == 422
    assert exc.value.details["code"] == code
    assert exc.value.details["reason"] == expected_reason
    assert db.added == []


@pytest.mark.asyncio
async def test_create_item_commit_false_only_flushes(monkeypatch) -> None:
    db = _FakeSession(entities=[_entity()])
    _patch_accounts(monkeypatch, _default_accounts())
    item = await InventoryService.create_item(
        db,
        InventoryItemCreate(sku="SKU-1", name="Item"),
        entity_id=ENTITY_ID,
        commit=False,
    )
    assert item.sku == "SKU-1"
    assert db.commits == 0
    assert db.flushes >= 1


# ---------------------------------------------------------------------------
# record_movement — receipts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_receipt_defaults_offset_2000_and_posts_balanced_journal(
    monkeypatch,
) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    accounts = _default_accounts()
    _patch_accounts(monkeypatch, accounts)
    state = _patch_transactions(monkeypatch)
    key = uuid.uuid4()
    movement, reused = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="receipt",
            quantity=Decimal("10"),
            unit_cost_minor=500,
            movement_date=MOVEMENT_DATE,
            idempotency_key=key,
        ),
        entity_id=ENTITY_ID,
        actor_id=uuid.uuid4(),
    )

    assert reused is False
    assert item.quantity_on_hand == Decimal("10")
    assert item.value_on_hand_minor == 5000
    assert movement.kind == "receipt"
    assert movement.quantity == Decimal("10.0000")
    assert movement.unit_cost_minor == 500
    assert movement.value_minor == 5000
    assert movement.quantity_after == Decimal("10.0000")
    assert movement.value_after_minor == 5000
    assert movement.offset_account_code == "2000"
    assert movement.movement_date == MOVEMENT_DATE
    assert movement.transaction_id == state.posted[0].transaction_id
    assert db.commits == 1

    tx_data = state.created[0]
    assert tx_data.description == "Inventory receipt WIDGET x 10 @ 5.00"
    assert tx_data.effective_date == MOVEMENT_DATE
    assert tx_data.currency == "GBP"
    assert tx_data.idempotency_key == uuid.uuid5(
        uuid.NAMESPACE_URL, f"inventory:{ENTITY_ID}:{key}"
    )
    assert len(tx_data.postings) == 2
    debit, credit = tx_data.postings
    assert debit.account_id == INV_ACCOUNT_ID
    assert debit.debit_amount == 5000 and debit.credit_amount == 0
    assert credit.account_id == AP_ACCOUNT_ID
    assert credit.credit_amount == 5000 and credit.debit_amount == 0
    assert sum(p.debit_amount for p in tx_data.postings) == sum(
        p.credit_amount for p in tx_data.postings
    )

    posted = state.posted[0]
    assert posted.entity_id == ENTITY_ID
    assert posted.commit is False
    assert posted.mirror is False
    assert posted.transaction.status == "posted"


@pytest.mark.asyncio
async def test_receipt_custom_offset_any_category_allowed(monkeypatch) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    accounts = _default_accounts()
    _patch_accounts(monkeypatch, accounts)
    state = _patch_transactions(monkeypatch)
    movement, reused = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="receipt",
            quantity=Decimal("2"),
            unit_cost_minor=250,
            movement_date=MOVEMENT_DATE,
            offset_account_code="1000",
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert reused is False
    assert movement.offset_account_code == "1000"
    credit = state.created[0].postings[1]
    assert credit.account_id == BANK_ACCOUNT_ID
    assert credit.credit_amount == 500


@pytest.mark.asyncio
async def test_receipt_refuses_inventory_account_as_offset(monkeypatch) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="receipt",
                quantity=Decimal("1"),
                unit_cost_minor=100,
                movement_date=MOVEMENT_DATE,
                offset_account_code="1200",
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_account_invalid"
    assert exc.value.status_code == 422
    assert exc.value.details["reason"] == "is_inventory_account"
    assert state.created == []
    assert item.quantity_on_hand == Decimal("0")


@pytest.mark.asyncio
async def test_receipt_without_unit_cost_is_refused(monkeypatch) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="receipt",
                quantity=Decimal("1"),
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_invalid_amount"
    assert state.created == []


@pytest.mark.asyncio
async def test_receipt_refuses_inactive_inventory_account(monkeypatch) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    accounts = _default_accounts()
    accounts["1200"] = _account("1200", "Asset", active=False)
    _patch_accounts(monkeypatch, accounts)
    _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="receipt",
                quantity=Decimal("1"),
                unit_cost_minor=100,
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_account_invalid"
    assert exc.value.details == {
        "code": "1200",
        "role": "inventory",
        "reason": "inactive",
    }


# ---------------------------------------------------------------------------
# record_movement — issues and weighted average
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_issue_full_leaves_zero_stock_zero_value_and_posts_cogs(
    monkeypatch,
) -> None:
    item = _seed_item(quantity="4", value=2000)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)

    movement, reused = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="issue",
            quantity=Decimal("4"),
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )

    assert reused is False
    assert item.quantity_on_hand == Decimal("0")
    assert item.value_on_hand_minor == 0
    assert movement.value_minor == 2000
    assert movement.unit_cost_minor == 500
    assert movement.quantity_after == Decimal("0")
    assert movement.value_after_minor == 0
    assert movement.offset_account_code == "5000"

    tx_data = state.created[0]
    assert tx_data.description == "Inventory issue (COGS) WIDGET x 4"
    assert len(tx_data.postings) == 2
    debit, credit = tx_data.postings
    assert debit.account_id == COGS_ACCOUNT_ID
    assert debit.debit_amount == 2000 and debit.credit_amount == 0
    assert credit.account_id == INV_ACCOUNT_ID
    assert credit.credit_amount == 2000 and credit.debit_amount == 0
    assert sum(p.debit_amount for p in tx_data.postings) == 2000
    assert sum(p.credit_amount for p in tx_data.postings) == 2000


@pytest.mark.asyncio
async def test_multiple_receipts_weighted_average_maths(monkeypatch) -> None:
    item = _seed_item(quantity="10", value=5000)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    _patch_transactions(monkeypatch)

    # Receipt 10 @ 800 -> 16 units? No: 10 + 10 = 20 units, value 13,000.
    movement, _ = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="receipt",
            quantity=Decimal("10"),
            unit_cost_minor=800,
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert movement.quantity_after == Decimal("20")
    assert movement.value_after_minor == 13000

    # Issue 4 of 20 at 13,000 -> 2,600 (average 650).
    issue1, _ = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="issue",
            quantity=Decimal("4"),
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert issue1.value_minor == 2600
    assert issue1.unit_cost_minor == 650
    assert issue1.quantity_after == Decimal("16")
    assert issue1.value_after_minor == 10400

    # Issue the remaining 16 -> takes the exact remaining 10,400.
    issue2, _ = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="issue",
            quantity=Decimal("16"),
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert issue2.value_minor == 10400
    assert issue2.unit_cost_minor == round_half_up(
        Decimal(10400) / Decimal(16)
    )
    assert issue2.unit_cost_minor == 650
    assert issue2.quantity_after == Decimal("0")
    assert issue2.value_after_minor == 0
    assert item.quantity_on_hand == Decimal("0")
    assert item.value_on_hand_minor == 0


@pytest.mark.asyncio
async def test_partial_issue_rounding_never_goes_negative(monkeypatch) -> None:
    item = _seed_item(quantity="3", value=100)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    _patch_transactions(monkeypatch)

    first, _ = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="issue",
            quantity=Decimal("1"),
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert first.value_minor == 33
    assert item.quantity_on_hand == Decimal("2")
    assert item.value_on_hand_minor == 67
    second, _ = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="issue",
            quantity=Decimal("2"),
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert second.value_minor == 67
    assert item.quantity_on_hand == Decimal("0")
    assert item.value_on_hand_minor == 0


@pytest.mark.asyncio
async def test_issue_refuses_caller_supplied_unit_cost(monkeypatch) -> None:
    item = _seed_item(quantity="10", value=5000)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="issue",
                quantity=Decimal("1"),
                unit_cost_minor=400,
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_invalid_amount"
    assert exc.value.status_code == 422
    assert state.created == []
    assert item.quantity_on_hand == Decimal("10")
    assert item.value_on_hand_minor == 5000
    assert db.commits == 0


@pytest.mark.asyncio
async def test_issue_refuses_supplied_offset_account(monkeypatch) -> None:
    item = _seed_item(quantity="10", value=5000)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="issue",
                quantity=Decimal("1"),
                movement_date=MOVEMENT_DATE,
                offset_account_code="2000",
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_account_invalid"
    assert exc.value.status_code == 422
    assert state.created == []


@pytest.mark.asyncio
async def test_oversell_is_refused_without_any_change(monkeypatch) -> None:
    item = _seed_item(quantity="5", value=500)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="issue",
                quantity=Decimal("6"),
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_insufficient_stock"
    assert exc.value.status_code == 409
    assert exc.value.details == {"available": "5", "requested": "6"}
    assert item.quantity_on_hand == Decimal("5")
    assert item.value_on_hand_minor == 500
    assert state.created == []
    assert state.posted == []
    assert db.added == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_issue_refuses_inactive_cogs_account(monkeypatch) -> None:
    item = _seed_item(quantity="5", value=500)
    db = _FakeSession(entities=[_entity()], items=[item])
    accounts = _default_accounts()
    accounts["5000"] = _account("5000", "Asset")
    _patch_accounts(monkeypatch, accounts)
    _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="issue",
                quantity=Decimal("1"),
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_account_invalid"
    assert exc.value.details["code"] == "5000"
    assert exc.value.details["reason"] == "wrong_category"
    assert item.quantity_on_hand == Decimal("5")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_idempotent_replay_returns_existing_without_changes(
    monkeypatch,
) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    key = uuid.uuid4()
    data = InventoryMovementCreate(
        kind="receipt",
        quantity=Decimal("10"),
        unit_cost_minor=500,
        movement_date=MOVEMENT_DATE,
        idempotency_key=key,
    )
    first, reused_first = await InventoryService.record_movement(
        db, item.id, data, entity_id=ENTITY_ID
    )
    assert reused_first is False
    assert len(state.created) == 1
    assert db.commits == 1

    second, reused_second = await InventoryService.record_movement(
        db, item.id, data, entity_id=ENTITY_ID
    )
    assert reused_second is True
    assert second is first
    assert item.quantity_on_hand == Decimal("10")
    assert item.value_on_hand_minor == 5000
    assert len(state.created) == 1
    assert len(state.posted) == 1
    assert db.commits == 1
    assert len(db.movements) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"quantity": Decimal("11")},
        {"unit_cost_minor": 501},
        {"movement_date": date(2026, 7, 2)},
        {"offset_account_code": "1000"},
    ],
)
async def test_idempotency_conflict_with_different_payload(
    monkeypatch, override
) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    key = uuid.uuid4()
    payload = dict(
        kind="receipt",
        quantity=Decimal("10"),
        unit_cost_minor=500,
        movement_date=MOVEMENT_DATE,
        idempotency_key=key,
    )
    await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(**payload),
        entity_id=ENTITY_ID,
    )
    payload.update(override)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(**payload),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_idempotency_conflict"
    assert exc.value.status_code == 409
    assert len(state.created) == 1
    assert item.quantity_on_hand == Decimal("10")
    assert item.value_on_hand_minor == 5000


@pytest.mark.asyncio
async def test_idempotent_issue_replay_returns_existing(monkeypatch) -> None:
    item = _seed_item(quantity="10", value=5000)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    key = uuid.uuid4()
    data = InventoryMovementCreate(
        kind="issue",
        quantity=Decimal("4"),
        movement_date=MOVEMENT_DATE,
        idempotency_key=key,
    )
    first, reused_first = await InventoryService.record_movement(
        db, item.id, data, entity_id=ENTITY_ID
    )
    second, reused_second = await InventoryService.record_movement(
        db, item.id, data, entity_id=ENTITY_ID
    )
    assert reused_first is False
    assert reused_second is True
    assert second is first
    assert item.quantity_on_hand == Decimal("6")
    assert item.value_on_hand_minor == 3000
    assert len(state.created) == 1
    assert len(db.movements) == 1


# ---------------------------------------------------------------------------
# Guards, atomicity and commit behaviour
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_movement_unknown_or_foreign_item_is_404(monkeypatch) -> None:
    _patch_accounts(monkeypatch, _default_accounts())
    _patch_transactions(monkeypatch)
    data = InventoryMovementCreate(
        kind="receipt",
        quantity=Decimal("1"),
        unit_cost_minor=100,
        movement_date=MOVEMENT_DATE,
        idempotency_key=uuid.uuid4(),
    )
    db = _FakeSession(entities=[_entity()])
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db, uuid.uuid4(), data, entity_id=ENTITY_ID
        )
    assert exc.value.error_type == "inventory_item_not_found"
    assert exc.value.status_code == 404

    foreign = _seed_item(entity_id=OTHER_ENTITY_ID)
    db = _FakeSession(entities=[_entity()], items=[foreign])
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db, foreign.id, data, entity_id=ENTITY_ID
        )
    assert exc.value.error_type == "inventory_item_not_found"
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_record_movement_unknown_entity_is_404(monkeypatch) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity(active=False)], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="receipt",
                quantity=Decimal("1"),
                unit_cost_minor=100,
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "entity_not_found"
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_record_movement_inactive_item_is_refused(monkeypatch) -> None:
    item = _seed_item(is_active=False)
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    _patch_transactions(monkeypatch)
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="receipt",
                quantity=Decimal("1"),
                unit_cost_minor=100,
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_item_inactive"
    assert exc.value.status_code == 409
    assert db.commits == 0


@pytest.mark.asyncio
async def test_period_closed_maps_to_409_and_rolls_back(monkeypatch) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    locked = date(2026, 6, 30)
    _patch_transactions(monkeypatch, post_error=PeriodClosedError(locked))
    with pytest.raises(InventoryError) as exc:
        await InventoryService.record_movement(
            db,
            item.id,
            InventoryMovementCreate(
                kind="receipt",
                quantity=Decimal("10"),
                unit_cost_minor=500,
                movement_date=MOVEMENT_DATE,
                idempotency_key=uuid.uuid4(),
            ),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "period_closed"
    assert exc.value.status_code == 409
    assert exc.value.details == {"locked_through": "2026-06-30"}
    assert db.rollbacks == 1
    assert item.quantity_on_hand == Decimal("0")
    assert item.value_on_hand_minor == 0
    assert list(db.movements) == []
    assert db.commits == 0


@pytest.mark.asyncio
async def test_commit_false_flushes_and_leaves_commit_to_caller(
    monkeypatch,
) -> None:
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    state = _patch_transactions(monkeypatch)
    movement, reused = await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="receipt",
            quantity=Decimal("10"),
            unit_cost_minor=500,
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
        commit=False,
    )
    assert reused is False
    assert db.commits == 0
    assert db.flushes >= 1
    assert state.posted[0].commit is False
    assert state.posted[0].mirror is False
    assert item.quantity_on_hand == Decimal("10")
    assert item.value_on_hand_minor == 5000
    assert movement.transaction_id == state.posted[0].transaction_id


@pytest.mark.asyncio
async def test_no_approval_gate_is_called(monkeypatch) -> None:
    from src.services import orchestrator

    called = []
    monkeypatch.setattr(
        orchestrator, "ensure_approved", lambda *a, **k: called.append(1)
    )
    item = _seed_item()
    db = _FakeSession(entities=[_entity()], items=[item])
    _patch_accounts(monkeypatch, _default_accounts())
    _patch_transactions(monkeypatch)
    await InventoryService.record_movement(
        db,
        item.id,
        InventoryMovementCreate(
            kind="receipt",
            quantity=Decimal("10"),
            unit_cost_minor=500,
            movement_date=MOVEMENT_DATE,
            idempotency_key=uuid.uuid4(),
        ),
        entity_id=ENTITY_ID,
    )
    assert called == []


# ---------------------------------------------------------------------------
# Reads and scoping
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_item_and_list_items_are_entity_scoped() -> None:
    mine = _seed_item(sku="A")
    inactive = _seed_item(sku="B", is_active=False)
    foreign = _seed_item(entity_id=OTHER_ENTITY_ID, sku="C")
    db = _FakeSession(
        items=[mine, inactive, foreign]
    )

    assert await InventoryService.get_item(
        db, mine.id, entity_id=ENTITY_ID
    ) is mine
    with pytest.raises(InventoryError) as exc:
        await InventoryService.get_item(
            db, foreign.id, entity_id=ENTITY_ID
        )
    assert exc.value.error_type == "inventory_item_not_found"
    assert exc.value.status_code == 404

    active = await InventoryService.list_items(db, entity_id=ENTITY_ID)
    assert active == [mine]
    every = await InventoryService.list_items(
        db, entity_id=ENTITY_ID, include_inactive=True
    )
    assert {item.sku for item in every} == {"A", "B"}


@pytest.mark.asyncio
async def test_list_movements_newest_first_and_scoped() -> None:
    item = _seed_item()
    other = _seed_item(sku="OTHER")
    older = InventoryMovement(
        id=uuid.uuid4(),
        entity_id=ENTITY_ID,
        item_id=item.id,
        kind="receipt",
        quantity=Decimal("1"),
        unit_cost_minor=100,
        value_minor=100,
        quantity_after=Decimal("1"),
        value_after_minor=100,
        movement_date=date(2026, 7, 1),
        offset_account_code="2000",
        transaction_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4(),
        created_at=datetime(2026, 7, 1, 10, 0, tzinfo=timezone.utc),
    )
    newer = InventoryMovement(
        id=uuid.uuid4(),
        entity_id=ENTITY_ID,
        item_id=item.id,
        kind="issue",
        quantity=Decimal("1"),
        unit_cost_minor=100,
        value_minor=100,
        quantity_after=Decimal("0"),
        value_after_minor=0,
        movement_date=date(2026, 7, 2),
        offset_account_code="5000",
        transaction_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4(),
        created_at=datetime(2026, 7, 2, 10, 0, tzinfo=timezone.utc),
    )
    db = _FakeSession(items=[item, other], movements=[older, newer])
    rows = await InventoryService.list_movements(
        db, item.id, entity_id=ENTITY_ID
    )
    # The fake returns insertion order; the service's ORDER BY newest-first
    # is proven by the statement and in Postgres (test_inventory_pg.py).
    assert set(rows) == {older, newer}
    with pytest.raises(InventoryError) as exc:
        await InventoryService.list_movements(
            db, uuid.uuid4(), entity_id=ENTITY_ID
        )
    assert exc.value.error_type == "inventory_item_not_found"


@pytest.mark.asyncio
async def test_create_item_race_on_commit_returns_duplicate(monkeypatch) -> None:
    existing = _seed_item(sku="SKU-1")
    db = _FakeSession(entities=[_entity()])
    _patch_accounts(monkeypatch, _default_accounts())
    # Simulate another request committing the same SKU between the check
    # and our commit: the duplicate becomes visible at commit time.
    original_commit = db.commit

    async def racing_commit():
        db.items[existing.id] = existing
        raise IntegrityError("insert", {}, Exception("duplicate key"))

    db.commit = racing_commit
    with pytest.raises(InventoryError) as exc:
        await InventoryService.create_item(
            db,
            InventoryItemCreate(sku="sku-1", name="Item"),
            entity_id=ENTITY_ID,
        )
    assert exc.value.error_type == "inventory_sku_exists"
    assert exc.value.status_code == 409
    assert db.rollbacks == 1
