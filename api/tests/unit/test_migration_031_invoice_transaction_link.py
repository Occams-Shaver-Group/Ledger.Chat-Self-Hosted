"""F55 — migration 031 links an invoice to the journal it posts.

The column must exist on the model with the same shape the migration creates,
the revision must sit after 030, and the migration must be reversible: a
downgrade that leaves the FK or the index behind is not a downgrade.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa


def _load_migration():
    path = (
        Path(__file__).resolve().parents[2]
        / "alembic"
        / "versions"
        / "031_invoice_transaction_link.py"
    )
    spec = importlib.util.spec_from_file_location("migration_031", path)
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


def test_revision_sits_after_030() -> None:
    migration = _load_migration()
    assert migration.revision == "031"
    assert migration.down_revision == "030"


def test_upgrade_creates_the_column_index_and_restrict_fk() -> None:
    migration = _load_migration()
    recorder = _RecordingOp()
    migration.op = recorder
    migration.upgrade()

    kinds = [call[0] for call in recorder.calls]
    assert kinds == ["add_column", "create_index", "create_foreign_key"]

    _, table, column = recorder.calls[0]
    assert table == "invoices"
    assert column.name == "transaction_id"
    assert column.nullable is True
    assert isinstance(column.type, sa.types.TypeEngine)

    _, index_name, index_table, index_columns = recorder.calls[1]
    assert index_name == "ix_invoices_transaction_id"
    assert index_table == "invoices"
    assert index_columns == ["transaction_id"]

    _, fk_name, source, referent, local, remote, ondelete = recorder.calls[2]
    assert fk_name == "fk_invoices_transaction_id_transactions"
    assert (source, referent) == ("invoices", "transactions")
    assert (local, remote) == (["transaction_id"], ["id"])
    assert ondelete == "RESTRICT"


def test_downgrade_undoes_exactly_what_upgrade_did() -> None:
    migration = _load_migration()
    recorder = _RecordingOp()
    migration.op = recorder
    migration.downgrade()

    assert [call[0] for call in recorder.calls] == [
        "drop_constraint",
        "drop_index",
        "drop_column",
    ]
    assert recorder.calls[0][1] == "fk_invoices_transaction_id_transactions"
    assert recorder.calls[1][1] == "ix_invoices_transaction_id"
    assert recorder.calls[2][1:3] == ("invoices", "transaction_id")


def test_model_matches_the_migration() -> None:
    """The ORM column, its FK and the status property exist."""
    from src.models.invoice import Invoice

    column = Invoice.__table__.c.transaction_id
    assert column.nullable is True
    assert [fk.target_fullname for fk in column.foreign_keys] == ["transactions.id"]
    assert column.index is True
    # transaction_status is the correlated status of the linked journal.
    assert "transaction_status" in Invoice.__mapper__.column_attrs
