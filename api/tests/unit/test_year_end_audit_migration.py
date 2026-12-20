"""Slice 6 — migration 063 (year-end audit events) and its model."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _load(name: str, revision: str):
    path = VERSIONS / name
    spec = importlib.util.spec_from_file_location(f"migration_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    """Records alembic operations without touching a database."""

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


INDEXES = {
    "ix_year_end_audit_events_entity_id": ["entity_id"],
    "ix_year_end_audit_events_close_id": ["close_id"],
    "ix_year_end_audit_events_created_at": ["created_at"],
}


# ---------------------------------------------------------------------------
# Revision chain
# ---------------------------------------------------------------------------


def test_063_sits_on_062() -> None:
    migration = _load("063_year_end_audit.py", "063")
    assert migration.revision == "063"
    assert migration.down_revision == "062"


def test_alembic_head_is_066() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    api_root = Path(__file__).resolve().parents[2]
    config = Config(str(api_root / "alembic.ini"))
    config.set_main_option("script_location", str(api_root / "alembic"))
    scripts = ScriptDirectory.from_config(config)

    assert scripts.get_heads() == ["066"]
    head = scripts.get_revision("066")
    assert head.down_revision == "065"
    previous = scripts.get_revision("065")
    assert previous.down_revision == "064"
    previous = scripts.get_revision("064")
    assert previous.down_revision == "063"
    previous = scripts.get_revision("063")
    assert previous.down_revision == "062"
    previous = scripts.get_revision("062")
    assert previous.down_revision == "061"


# ---------------------------------------------------------------------------
# Recorded migration operations
# ---------------------------------------------------------------------------


def test_063_upgrade_creates_table_constraint_and_indexes() -> None:
    migration = _load("063_year_end_audit.py", "063")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    created_tables = [
        call[1] for call in recorder.calls if call[0] == "create_table"
    ]
    assert created_tables == ["year_end_audit_events"]

    created_indexes = {}
    for call in recorder.calls:
        if call[0] == "create_index":
            _, name, index_table, columns, unique, kw = call
            assert index_table == "year_end_audit_events"
            created_indexes[name] = columns
    assert created_indexes == INDEXES

    table_items = next(
        call[2] for call in recorder.calls if call[0] == "create_table"
    )
    table = sa.Table("year_end_audit_events", sa.MetaData(), *table_items)

    columns = {column.name: column for column in table.columns}
    assert list(columns) == [
        "id",
        "close_id",
        "entity_id",
        "actor_id",
        "action",
        "period_start",
        "period_end",
        "pack_version",
        "pack_hash",
        "reason",
        "details",
        "created_at",
    ]
    assert columns["id"].primary_key is True
    assert columns["id"].server_default is not None
    assert columns["close_id"].nullable is True
    assert columns["entity_id"].nullable is False
    assert columns["actor_id"].nullable is True
    assert columns["action"].nullable is False
    assert isinstance(columns["action"].type, sa.String)
    assert columns["action"].type.length == 32
    assert columns["period_start"].nullable is True
    assert isinstance(columns["period_start"].type, sa.Date)
    assert columns["period_end"].nullable is True
    assert isinstance(columns["period_end"].type, sa.Date)
    assert columns["pack_version"].nullable is True
    assert isinstance(columns["pack_version"].type, sa.Integer)
    assert columns["pack_hash"].nullable is True
    assert isinstance(columns["pack_hash"].type, sa.String)
    assert columns["pack_hash"].type.length == 64
    assert columns["reason"].nullable is True
    assert isinstance(columns["reason"].type, sa.Text)
    assert columns["details"].nullable is True
    assert columns["created_at"].nullable is False

    fks = {
        column.name: {
            (fk.target_fullname, fk.ondelete)
            for fk in column.foreign_keys
        }
        for column in table.columns
        if column.foreign_keys
    }
    assert fks == {
        "close_id": {("fiscal_year_closes.id", "SET NULL")},
        "entity_id": {("entities.id", "RESTRICT")},
        "actor_id": {("users.id", "SET NULL")},
    }

    action_check = next(
        item
        for item in table_items
        if isinstance(item, sa.CheckConstraint)
        and item.name == "ck_year_end_audit_events_action"
    )
    for action in ("close", "reopen", "pack_generated"):
        assert f"'{action}'" in str(action_check.sqltext)


def test_063_downgrade_drops_indexes_then_table() -> None:
    migration = _load("063_year_end_audit.py", "063")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()

    calls = recorder.calls
    assert [call[0] for call in calls] == [
        "drop_index",
        "drop_index",
        "drop_index",
        "drop_table",
    ]
    dropped_indexes = {
        call[1]: call[2] for call in calls if call[0] == "drop_index"
    }
    assert dropped_indexes == {
        name: "year_end_audit_events" for name in INDEXES
    }
    assert calls[-1] == ("drop_table", "year_end_audit_events")


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


def test_year_end_audit_event_model_matches_contract() -> None:
    from src.models import YearEndAuditEvent
    from src.models.year_end import YearEndAuditEvent as ModelEvent

    assert YearEndAuditEvent is ModelEvent
    assert YearEndAuditEvent.__tablename__ == "year_end_audit_events"

    table = YearEndAuditEvent.__table__
    assert table.c.id.primary_key is True
    assert table.c.close_id.nullable is True
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in table.c.close_id.foreign_keys
    } == {("fiscal_year_closes.id", "SET NULL")}
    assert table.c.entity_id.nullable is False
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in table.c.entity_id.foreign_keys
    } == {("entities.id", "RESTRICT")}
    assert table.c.actor_id.nullable is True
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in table.c.actor_id.foreign_keys
    } == {("users.id", "SET NULL")}

    assert table.c.action.nullable is False
    assert isinstance(table.c.action.type, sa.String)
    assert table.c.action.type.length == 32
    assert table.c.period_start.nullable is True
    assert isinstance(table.c.period_start.type, sa.Date)
    assert table.c.period_end.nullable is True
    assert isinstance(table.c.period_end.type, sa.Date)
    assert table.c.pack_version.nullable is True
    assert isinstance(table.c.pack_version.type, sa.Integer)
    assert table.c.pack_hash.nullable is True
    assert isinstance(table.c.pack_hash.type, sa.String)
    assert table.c.pack_hash.type.length == 64
    assert table.c.reason.nullable is True
    assert isinstance(table.c.reason.type, sa.Text)
    assert table.c.details.nullable is True
    assert table.c.created_at.nullable is False

    indexes = {index.name: index for index in table.indexes}
    for name, expected_columns in INDEXES.items():
        assert name in indexes
        assert [column.name for column in indexes[name].columns] == expected_columns

    action_check = next(
        constraint
        for constraint in table.constraints
        if isinstance(constraint, sa.CheckConstraint)
        and constraint.name == "ck_year_end_audit_events_action"
    )
    for action in ("close", "reopen", "pack_generated"):
        assert f"'{action}'" in str(action_check.sqltext)
