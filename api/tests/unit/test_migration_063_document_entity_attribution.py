"""P9 — migration 063 attributes existing documents, but only when it can.

No Postgres is available here, so the migration's *statements* are run against
SQLite: the guarded UPDATE's behaviour is executed, not string-matched.  SQLite
shares the two facts the rule rests on — a scalar subquery and a three-valued
NULL comparison — which is exactly the behaviour under test.

What the tests pin:

* one active entity → every NULL document is stamped with it;
* more than one active entity (and zero active entities) → nothing is guessed,
  the rows stay NULL, and the operator gets a notice naming the count;
* an already-attributed row is never re-pointed, including away from a
  soft-deleted entity;
* the column stays nullable (the global book is a real deployment) and the
  downgrade writes nothing (there is no older state to restore).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import sqlalchemy as sa

VERSIONS = Path(__file__).resolve().parents[2] / "alembic" / "versions"


def _load():
    path = VERSIONS / "063_document_entity_attribution.py"
    spec = importlib.util.spec_from_file_location("migration_063", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _RecordingOp:
    """Run the migration's statements on a real (SQLite) connection."""

    def __init__(self, connection: sa.Connection) -> None:
        self.connection = connection
        self.calls: list[str] = []

    def execute(self, statement) -> None:
        sql = str(statement)
        self.calls.append(sql)
        self.connection.execute(sa.text(sql))

    def get_bind(self) -> sa.Connection:
        return self.connection


def _world(active: list[str], inactive: list[str], documents: list[str | None]):
    """An engine holding exactly the two tables the migration touches."""
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE entities (id CHAR(36) NOT NULL, is_active BOOLEAN NOT NULL)"
            )
        )
        conn.execute(
            sa.text("CREATE TABLE documents (id CHAR(36) NOT NULL, entity_id CHAR(36))")
        )
        for entity_id in active:
            conn.execute(
                sa.text("INSERT INTO entities VALUES (:id, 1)"), {"id": entity_id}
            )
        for entity_id in inactive:
            conn.execute(
                sa.text("INSERT INTO entities VALUES (:id, 0)"), {"id": entity_id}
            )
        for index, entity_id in enumerate(documents):
            conn.execute(
                sa.text("INSERT INTO documents VALUES (:id, :entity)"),
                {"id": f"doc-{index}", "entity": entity_id},
            )
    return engine


def _entity_of(conn: sa.Connection, document_id: str):
    return conn.execute(
        sa.text("SELECT entity_id FROM documents WHERE id = :id"), {"id": document_id}
    ).scalar()


def test_revision_sits_after_062() -> None:
    migration = _load()
    assert migration.revision == "063"
    assert migration.down_revision == "062"


def test_one_active_entity_attributes_every_null_document() -> None:
    """The unambiguous case: one live company, so the NULLs are its own."""
    migration = _load()
    engine = _world(active=["active"], inactive=["gone"], documents=[None, None, "gone"])
    try:
        with engine.begin() as conn:
            migration.op = _RecordingOp(conn)
            migration.upgrade()

            assert _entity_of(conn, "doc-0") == "active"
            assert _entity_of(conn, "doc-1") == "active"
            # Already attributed: never re-pointed, even away from a
            # soft-deleted company.  Attribution is a fact, not a guess.
            assert _entity_of(conn, "doc-2") == "gone"
    finally:
        engine.dispose()


def test_two_active_entities_leave_the_rows_null_and_say_so(capsys) -> None:
    """Refusing to guess is the point; silence about it would not be."""
    migration = _load()
    engine = _world(active=["one", "two"], inactive=[], documents=[None, None])
    try:
        with engine.begin() as conn:
            migration.op = _RecordingOp(conn)
            migration.upgrade()

            assert _entity_of(conn, "doc-0") is None
            assert _entity_of(conn, "doc-1") is None

        notice = capsys.readouterr().out
        assert "063_document_entity_attribution" in notice
        assert "2 document row(s) left unattributed" in notice
        assert "2 active entities" in notice
    finally:
        engine.dispose()


def test_no_active_entity_also_guesses_nothing(capsys) -> None:
    """Every company soft-deleted is still not "one company"."""
    migration = _load()
    engine = _world(active=[], inactive=["gone"], documents=[None])
    try:
        with engine.begin() as conn:
            migration.op = _RecordingOp(conn)
            migration.upgrade()

            assert _entity_of(conn, "doc-0") is None
        assert "1 document row(s) left unattributed" in capsys.readouterr().out
    finally:
        engine.dispose()


def test_a_fully_attributed_database_prints_nothing(capsys) -> None:
    """A clean deployment should not read as a warning."""
    migration = _load()
    engine = _world(active=["one"], inactive=[], documents=["one"])
    try:
        with engine.begin() as conn:
            migration.op = _RecordingOp(conn)
            migration.upgrade()
        assert capsys.readouterr().out == ""
    finally:
        engine.dispose()


def test_downgrade_writes_nothing() -> None:
    """053 owns the column; un-attributing proven rows is data loss, not a rollback."""
    migration = _load()
    engine = _world(active=["one"], inactive=[], documents=["one"])
    try:
        with engine.begin() as conn:
            recorder = _RecordingOp(conn)
            migration.op = recorder
            migration.downgrade()
            assert recorder.calls == []
            assert _entity_of(conn, "doc-0") == "one"
    finally:
        engine.dispose()


def test_the_model_column_stays_nullable() -> None:
    """NULL is the global book's scope; the migration must not close it."""
    from src.models.document import Document

    column = Document.__table__.c.entity_id
    assert column.nullable is True
    assert [fk.target_fullname for fk in column.foreign_keys] == ["entities.id"]
