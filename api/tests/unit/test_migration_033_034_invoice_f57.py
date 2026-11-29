"""F57 — migrations 033 (per-line revenue account) and 034 (entity scope).

The columns must exist on the models with the shapes the migrations create,
each revision must sit on its predecessor, and both must be reversible: a
downgrade that leaves an FK or an index behind is not a downgrade.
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
    """Records the alembic operations without touching a database."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def add_column(self, table, column):
        self.calls.append(("add_column", table, column))

    def drop_column(self, table, name):
        self.calls.append(("drop_column", table, name))

    def create_index(self, name, table, columns):
        self.calls.append(("create_index", name, table, columns))

    def drop_index(self, name, table_name):
        self.calls.append(("drop_index", name, table_name))

    def create_foreign_key(self, name, source, referent, local, remote, ondelete=None):
        self.calls.append(
            ("create_foreign_key", name, source, referent, local, remote, ondelete)
        )

    def drop_constraint(self, name, table, type_):
        self.calls.append(("drop_constraint", name, table, type_))

    def execute(self, statement):
        self.calls.append(("execute", str(statement)))


# ---------------------------------------------------------------------------
# 033 — invoice_lines.revenue_account_code
# ---------------------------------------------------------------------------


def test_033_sits_after_032() -> None:
    migration = _load("033_invoice_line_revenue_account.py", "033")
    assert migration.revision == "033"
    assert migration.down_revision == "032"


def test_033_upgrade_adds_a_nullable_varchar_and_downgrade_drops_it() -> None:
    migration = _load("033_invoice_line_revenue_account.py", "033")

    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()
    assert [call[0] for call in recorder.calls] == ["add_column"]
    _, table, column = recorder.calls[0]
    assert table == "invoice_lines"
    assert column.name == "revenue_account_code"
    assert column.nullable is True
    assert isinstance(column.type, sa.String)
    assert column.type.length == 10

    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()
    assert recorder.calls == [("drop_column", "invoice_lines", "revenue_account_code")]


def test_033_model_matches() -> None:
    from src.models.invoice import InvoiceLine

    column = InvoiceLine.__table__.c.revenue_account_code
    assert column.nullable is True
    assert isinstance(column.type, sa.String)
    assert column.type.length == 10


# ---------------------------------------------------------------------------
# 034 — invoices.entity_id
# ---------------------------------------------------------------------------


def test_034_sits_after_033() -> None:
    migration = _load("034_invoice_entity_scope.py", "034")
    assert migration.revision == "034"
    assert migration.down_revision == "033"


def test_034_upgrade_adds_column_index_restrict_fk_and_backfills() -> None:
    migration = _load("034_invoice_entity_scope.py", "034")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    kinds = [call[0] for call in recorder.calls]
    assert kinds == ["add_column", "create_index", "create_foreign_key", "execute"]

    _, table, column = recorder.calls[0]
    assert table == "invoices"
    assert column.name == "entity_id"
    assert column.nullable is True

    _, index_name, index_table, index_columns = recorder.calls[1]
    assert index_name == "ix_invoices_entity_id"
    assert index_table == "invoices"
    assert index_columns == ["entity_id"]

    _, fk_name, source, referent, local, remote, ondelete = recorder.calls[2]
    assert fk_name == "fk_invoices_entity_id_entities"
    assert (source, referent) == ("invoices", "entities")
    assert (local, remote) == (["entity_id"], ["id"])
    assert ondelete == "RESTRICT"

    # The backfill only claims the unambiguous case: exactly one active entity.
    backfill = recorder.calls[3][1]
    assert "UPDATE invoices" in backfill
    assert "is_active = true" in backfill
    assert "= 1" in backfill


def test_034_downgrade_undoes_exactly_what_upgrade_did() -> None:
    migration = _load("034_invoice_entity_scope.py", "034")
    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()

    assert [call[0] for call in recorder.calls] == [
        "drop_constraint",
        "drop_index",
        "drop_column",
    ]
    assert recorder.calls[0][1] == "fk_invoices_entity_id_entities"
    assert recorder.calls[1][1] == "ix_invoices_entity_id"
    assert recorder.calls[2][1:3] == ("invoices", "entity_id")


def test_034_model_matches() -> None:
    from src.models.invoice import Invoice

    column = Invoice.__table__.c.entity_id
    assert column.nullable is True
    assert [fk.target_fullname for fk in column.foreign_keys] == ["entities.id"]
    assert column.index is True
