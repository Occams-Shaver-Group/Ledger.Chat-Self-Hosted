"""F3 — migration 064 stores the declared mirror hub, and only that.

No Postgres is available here, so the migration's OPERATIONS are recorded:
what matters is that the column is additive, nullable, ten characters, sits
after 063, and that the downgrade removes exactly what the upgrade added.
There is no data to run (NULL is the correct state of every existing row —
they were mirrored greedily), so there is nothing to execute against SQLite.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _load():
    path = VERSIONS / "064_transaction_mirror_hub.py"
    spec = importlib.util.spec_from_file_location("migration_064", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    """Record add_column/drop_column calls instead of touching a database."""

    def __init__(self) -> None:
        self.added: list[tuple[str, sa.Column]] = []
        self.dropped: list[tuple[str, str]] = []

    def add_column(self, table_name: str, column: sa.Column) -> None:
        self.added.append((table_name, column))

    def drop_column(self, table_name: str, column_name: str) -> None:
        self.dropped.append((table_name, column_name))


def test_revision_sits_after_063() -> None:
    migration = _load()
    assert migration.revision == "064"
    assert migration.down_revision == "063"


def test_upgrade_adds_a_nullable_ten_char_code(monkeypatch) -> None:
    migration = _load()
    recorder = _RecordingOp()
    monkeypatch.setattr(migration, "op", recorder)

    migration.upgrade()

    assert len(recorder.added) == 1
    table, column = recorder.added[0]
    assert table == "transactions"
    assert column.name == "mirror_hub_account_code"
    assert isinstance(column.type, sa.String)
    assert column.type.length == 10
    # NULL is what every pre-F3 row means: greedy pairing, no re-narration.
    assert column.nullable is True
    assert recorder.dropped == []


def test_downgrade_removes_exactly_the_hub(monkeypatch) -> None:
    migration = _load()
    recorder = _RecordingOp()
    monkeypatch.setattr(migration, "op", recorder)

    migration.downgrade()

    assert recorder.dropped == [("transactions", "mirror_hub_account_code")]
    assert recorder.added == []
