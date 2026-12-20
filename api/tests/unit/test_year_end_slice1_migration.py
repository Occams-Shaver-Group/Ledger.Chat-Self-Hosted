"""Slice 1 — migration 062 (year-end close foundation) and its models.

Migration 062 adds ``entities.accounting_reference_date`` and creates the
four year-end tables: filing periods, fiscal-year closes, per-entity period
locks and generated accounts-pack files. These tests prove the recorded
upgrade/downgrade operations, the revision chain, and that the SQLAlchemy
models match the contract shapes without touching a database.
"""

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

    def add_column(self, table, column):
        self.calls.append(("add_column", table, column))

    def drop_column(self, table, name):
        self.calls.append(("drop_column", table, name))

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


TABLES = [
    "filing_periods",
    "fiscal_year_closes",
    "period_locks",
    "year_end_pack_files",
]

INDEXES = {
    "ix_filing_periods_entity_id",
    "ix_filing_periods_entity_dates",
    "uq_fiscal_year_closes_entity_year_active",
    "ix_fiscal_year_closes_entity_id",
    "ix_fiscal_year_closes_status",
    "ix_fiscal_year_closes_approval_request_id",
    "ix_period_locks_close_id",
}


def _check(table: sa.Table, name: str) -> sa.CheckConstraint:
    return next(
        c
        for c in table.constraints
        if isinstance(c, sa.CheckConstraint) and c.name == name
    )


# ---------------------------------------------------------------------------
# Revision chain
# ---------------------------------------------------------------------------


def test_062_sits_on_061() -> None:
    migration = _load("062_year_end_close.py", "062")
    assert migration.revision == "062"
    assert migration.down_revision == "061"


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


def test_062_upgrade_adds_reference_date_and_creates_tables() -> None:
    migration = _load("062_year_end_close.py", "062")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    kinds = [call[0] for call in recorder.calls]
    assert kinds[0] == "add_column"
    _, table, column = recorder.calls[0]
    assert table == "entities"
    assert column.name == "accounting_reference_date"
    assert column.nullable is True
    assert isinstance(column.type, sa.Date)

    created_tables = [
        call[1] for call in recorder.calls if call[0] == "create_table"
    ]
    assert created_tables == TABLES

    created_indexes = {}
    for call in recorder.calls:
        if call[0] == "create_index":
            _, name, index_table, columns, unique, kw = call
            created_indexes[name] = (index_table, columns, unique, kw)
    assert set(created_indexes) == INDEXES

    index_table, columns, unique, kw = created_indexes[
        "uq_fiscal_year_closes_entity_year_active"
    ]
    assert index_table == "fiscal_year_closes"
    assert columns == ["entity_id", "fiscal_year_end"]
    assert unique is True
    assert str(kw["postgresql_where"]) == "status <> 'reopened'"


def test_062_upgrade_table_contents_match_contract() -> None:
    migration = _load("062_year_end_close.py", "062")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    tables = {
        call[1]: call[2] for call in recorder.calls if call[0] == "create_table"
    }

    filing_checks = {
        item.name
        for item in tables["filing_periods"]
        if isinstance(item, sa.CheckConstraint)
    }
    assert {"ck_filing_periods_dates", "ck_filing_periods_regime_nonempty"} <= filing_checks

    close_checks = {
        item.name
        for item in tables["fiscal_year_closes"]
        if isinstance(item, sa.CheckConstraint)
    }
    assert {
        "ck_fiscal_year_closes_dates",
        "ck_fiscal_year_closes_status",
        "ck_fiscal_year_closes_pack_version_positive",
    } <= close_checks
    status_check = next(
        item
        for item in tables["fiscal_year_closes"]
        if isinstance(item, sa.CheckConstraint)
        and item.name == "ck_fiscal_year_closes_status"
    )
    for status in ("open", "review", "closing", "closed", "reopened"):
        assert status in str(status_check.sqltext)

    pack_checks = {
        item.name
        for item in tables["year_end_pack_files"]
        if isinstance(item, sa.CheckConstraint)
    }
    assert {
        "ck_year_end_pack_files_bytes_nonnegative",
        "ck_year_end_pack_files_has_storage",
        "ck_year_end_pack_files_sha256_len",
    } <= pack_checks
    recorded_pack = sa.Table(
        "year_end_pack_files", sa.MetaData(), *tables["year_end_pack_files"]
    )
    pack_unique = next(
        item
        for item in recorded_pack.constraints
        if isinstance(item, sa.UniqueConstraint)
        and item.name == "uq_year_end_pack_files_close_filename"
    )
    assert [col.name for col in pack_unique.columns] == [
        "close_id",
        "filename",
    ]


def test_062_downgrade_drops_indexes_tables_and_column() -> None:
    migration = _load("062_year_end_close.py", "062")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()

    calls = recorder.calls
    dropped_indexes = {
        call[1] for call in calls if call[0] == "drop_index"
    }
    assert dropped_indexes == INDEXES

    dropped_tables = [call[1] for call in calls if call[0] == "drop_table"]
    assert dropped_tables == [
        "year_end_pack_files",
        "period_locks",
        "fiscal_year_closes",
        "filing_periods",
    ]

    # Every index is dropped before the table it belongs to.
    for position, call in enumerate(calls):
        if call[0] != "drop_index":
            continue
        index_table = call[2]
        table_drop = next(
            i
            for i, candidate in enumerate(calls)
            if candidate == ("drop_table", index_table)
        )
        assert position < table_drop

    assert calls[-1] == ("drop_column", "entities", "accounting_reference_date")


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def test_year_end_models_tables_and_columns() -> None:
    from src.models.entity import Entity
    from src.models.year_end import (
        FilingPeriod,
        FiscalYearClose,
        PeriodLock,
        YearEndPackFile,
    )

    assert FilingPeriod.__tablename__ == "filing_periods"
    assert FiscalYearClose.__tablename__ == "fiscal_year_closes"
    assert PeriodLock.__tablename__ == "period_locks"
    assert YearEndPackFile.__tablename__ == "year_end_pack_files"

    reference = Entity.__table__.c.accounting_reference_date
    assert reference.nullable is True
    assert isinstance(reference.type, sa.Date)

    filing = FilingPeriod.__table__
    assert filing.c.id.primary_key is True
    assert filing.c.entity_id.nullable is False
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in filing.c.entity_id.foreign_keys
    } == {("entities.id", "RESTRICT")}
    assert isinstance(filing.c.regime.type, sa.String)
    assert filing.c.regime.type.length == 32
    assert filing.c.start_date.nullable is False
    assert isinstance(filing.c.start_date.type, sa.Date)
    assert filing.c.end_date.nullable is False
    assert filing.c.label.nullable is False
    assert filing.c.statutory_reference.nullable is True
    assert filing.c.created_at.nullable is False
    assert filing.c.updated_at.nullable is False

    close = FiscalYearClose.__table__
    assert close.c.entity_id.nullable is False
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in close.c.entity_id.foreign_keys
    } == {("entities.id", "RESTRICT")}
    assert close.c.status.nullable is False
    assert close.c.pack_version.nullable is False
    for column_name, target in (
        ("retained_earnings_account_id", "accounts.id"),
        ("closing_journal_id", "transactions.id"),
        ("reversal_journal_id", "transactions.id"),
        ("closed_by", "users.id"),
        ("reopened_by", "users.id"),
        ("approval_request_id", "approval_requests.id"),
    ):
        column = close.c[column_name]
        assert column.nullable is True
        assert {
            (fk.target_fullname, fk.ondelete) for fk in column.foreign_keys
        } == {(target, "SET NULL")}
    for column_name in (
        "net_profit_minor",
        "pack_superseded_at",
        "closed_at",
        "reopened_at",
        "reopen_reason",
        "pack_manifest",
    ):
        assert close.c[column_name].nullable is True

    lock = PeriodLock.__table__
    assert lock.c.entity_id.primary_key is True
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in lock.c.entity_id.foreign_keys
    } == {("entities.id", "RESTRICT")}
    assert lock.c.locked_through.nullable is True
    assert isinstance(lock.c.locked_through.type, sa.Date)
    assert lock.c.close_id.nullable is True
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in lock.c.close_id.foreign_keys
    } == {("fiscal_year_closes.id", "SET NULL")}

    pack = YearEndPackFile.__table__
    assert pack.c.close_id.nullable is False
    assert {
        (fk.target_fullname, fk.ondelete)
        for fk in pack.c.close_id.foreign_keys
    } == {("fiscal_year_closes.id", "CASCADE")}
    for column_name in ("filename", "content_type", "bytes", "sha256"):
        assert pack.c[column_name].nullable is False
    assert pack.c.content.nullable is True
    assert isinstance(pack.c.content.type, sa.LargeBinary)
    assert pack.c.object_key.nullable is True


def test_fiscal_year_close_partial_unique_index_and_status_check() -> None:
    from src.models.year_end import VALID_CLOSE_STATUSES, FiscalYearClose

    table = FiscalYearClose.__table__
    index = next(
        idx
        for idx in table.indexes
        if idx.name == "uq_fiscal_year_closes_entity_year_active"
    )
    assert index.unique is True
    assert [column.name for column in index.columns] == [
        "entity_id",
        "fiscal_year_end",
    ]
    assert (
        str(index.dialect_options["postgresql"]["where"])
        == "status <> 'reopened'"
    )
    assert (
        str(index.dialect_options["sqlite"]["where"])
        == "status <> 'reopened'"
    )

    status_check = _check(table, "ck_fiscal_year_closes_status")
    assert set(VALID_CLOSE_STATUSES) == {
        "open",
        "review",
        "closing",
        "closed",
        "reopened",
    }
    for status in VALID_CLOSE_STATUSES:
        assert f"'{status}'" in str(status_check.sqltext)

    for name in (
        "ck_fiscal_year_closes_dates",
        "ck_fiscal_year_closes_pack_version_positive",
    ):
        _check(table, name)


def test_year_end_pack_file_constraints() -> None:
    from src.models.year_end import YearEndPackFile

    table = YearEndPackFile.__table__
    storage = _check(table, "ck_year_end_pack_files_has_storage")
    assert "content IS NOT NULL" in str(storage.sqltext)
    assert "object_key IS NOT NULL" in str(storage.sqltext)
    _check(table, "ck_year_end_pack_files_bytes_nonnegative")
    _check(table, "ck_year_end_pack_files_sha256_len")

    unique = next(
        constraint
        for constraint in table.constraints
        if isinstance(constraint, sa.UniqueConstraint)
        and constraint.name == "uq_year_end_pack_files_close_filename"
    )
    assert [column.name for column in unique.columns] == [
        "close_id",
        "filename",
    ]
