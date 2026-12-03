"""T3 entity scope: mixin, context, modes and the ``do_orm_execute`` tripwire.

The behavioural tests run on **in-memory SQLite** with two synthetic models and
a tiny declarative base, so they need no Postgres and cannot be influenced by
the application's schema.  The contract's static criteria -- the real models'
attributes and migration 053 -- are asserted separately at the bottom.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import (
    Column,
    ForeignKey,
    Integer,
    String,
    Table,
    create_engine,
    delete,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, aliased, mapped_column

from src.tenancy.scope_enforcement import (
    EntityScoped,
    UnscopedQuery,
    clear_violations,
    current_entity_scope,
    dropped_violations,
    entity_scope,
    scope_mode,
    violations,
)

API_DIR = Path(__file__).resolve().parents[1]
MIGRATION = API_DIR / "alembic" / "versions" / "053_entity_scope_columns.py"
MIGRATION_054 = API_DIR / "alembic" / "versions" / "054_entity_scope_remaining.py"
VERSIONS_DIR = API_DIR / "alembic" / "versions"


# ---------------------------------------------------------------------------
# Two synthetic models on a Base of their own
# ---------------------------------------------------------------------------


class ScopeBase(DeclarativeBase):
    """A base that shares nothing with the application's ``Base``."""


#: ``EntityScoped`` names ``entities.id``; the tiny metadata needs that table
#: or the FK cannot resolve at ``create_all`` time.
Table("entities", ScopeBase.metadata, Column("id", PgUUID(as_uuid=True), primary_key=True))


class Widget(EntityScoped, ScopeBase):
    __tablename__ = "widgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


class Gadget(EntityScoped, ScopeBase):
    __tablename__ = "gadgets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    widget_id: Mapped[int] = mapped_column(ForeignKey("widgets.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


class Sprocket(ScopeBase):
    """Deliberately *not* entity-scoped: there is no column to constrain."""

    __tablename__ = "sprockets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


WRITE_OPTIONS = {"synchronize_session": False}


@pytest.fixture(autouse=True)
def _clean_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test with ``off``, no scope and no recorded violations.

    ``off`` used to be the default, so this fixture only deleted the variable.
    T6 moved the default to ``log``; a test that means "off" must now say so.
    That is also the clearer intent -- each of these tests is about one mode's
    behaviour, so none of them should inherit a mode.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "off")
    current_entity_scope.set(None)
    clear_violations()
    yield
    clear_violations()
    current_entity_scope.set(None)


@pytest.fixture
def db():
    """An in-memory SQLite schema seeded with entity A and entity B data."""
    engine = create_engine("sqlite://")
    ScopeBase.metadata.create_all(engine)

    entity_a, entity_b = uuid.uuid4(), uuid.uuid4()
    with Session(engine) as session:
        session.add_all(
            [
                Widget(id=1, name="a-one", entity_id=entity_a),
                Widget(id=2, name="b-one", entity_id=entity_b),
                Gadget(id=1, widget_id=1, name="a-gadget", entity_id=entity_a),
                Gadget(id=2, widget_id=2, name="b-gadget", entity_id=entity_b),
            ]
        )
        session.commit()
    yield engine, entity_a, entity_b
    engine.dispose()


def _widget_ids(session: Session, statement) -> list[int]:
    return [widget.id for widget in session.execute(statement).scalars().all()]


# ---------------------------------------------------------------------------
# Criterion 3 -- mode off changes nothing
# ---------------------------------------------------------------------------


def test_off_mode_returns_every_entity(db) -> None:
    engine, _, _ = db
    assert scope_mode() == "off"
    with Session(engine) as session:
        assert _widget_ids(session, select(Widget)) == [1, 2]


def test_off_mode_ignores_a_scope(db) -> None:
    engine, entity_a, _ = db
    with Session(engine) as session, entity_scope(entity_a):
        assert _widget_ids(session, select(Widget)) == [1, 2]


def test_off_mode_allows_an_unpredicated_write(db) -> None:
    engine, _, _ = db
    with Session(engine) as session:
        session.execute(
            update(Widget).where(Widget.id == 2).values(name="renamed"),
            execution_options=WRITE_OPTIONS,
        )
        session.commit()
        assert session.get(Widget, 2).name == "renamed"
    assert violations() == ()


# ---------------------------------------------------------------------------
# Criteria 4-6 -- reads in enforce and log
# ---------------------------------------------------------------------------


def test_enforce_scopes_a_read(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, entity_a, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a):
        assert _widget_ids(session, select(Widget)) == [1]


def test_enforce_scopes_through_a_join_and_an_alias(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, entity_a, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")

    with Session(engine) as session, entity_scope(entity_a):
        joined = session.execute(
            select(Widget, Gadget).join(Gadget, Widget.id == Gadget.widget_id)
        ).all()
        assert [(widget.id, gadget.id) for widget, gadget in joined] == [(1, 1)]

        alias = aliased(Widget)
        assert [row.id for row in session.execute(select(alias)).scalars().all()] == [1]

        alias_of_gadget = aliased(Gadget)
        assert [
            row.id for row in session.execute(select(alias_of_gadget)).scalars().all()
        ] == [1]


def test_enforce_read_without_a_scope_raises(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, pytest.raises(UnscopedQuery, match="no entity scope"):
        session.execute(select(Widget)).scalars().all()


def test_log_read_without_a_scope_records_exactly_one_violation(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")

    with Session(engine) as session:
        assert _widget_ids(session, select(Widget)) == [1, 2]

    recorded = violations()
    assert len(recorded) == 1
    assert recorded[0].kind == "read"
    assert recorded[0].mode == "log"
    assert "widgets" in recorded[0].statement


def test_log_with_a_scope_filters_and_records_nothing(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, entity_a, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    with Session(engine) as session, entity_scope(entity_a):
        assert _widget_ids(session, select(Widget)) == [1]
    assert violations() == ()


# ---------------------------------------------------------------------------
# Criterion 7 -- writes
# ---------------------------------------------------------------------------


def test_enforce_rejects_a_write_with_no_scope(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, pytest.raises(UnscopedQuery, match="no entity scope"):
        session.execute(
            update(Widget).where(Widget.id == 1).values(name="nope"),
            execution_options=WRITE_OPTIONS,
        )


def test_enforce_bounds_an_unpredicated_write_to_the_scope(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No caller predicate is needed: the scope itself bounds the UPDATE.

    The write naming entity B's row matches nothing under scope A (rowcount 0)
    and the same statement naming A's row succeeds (rowcount 1).  The old
    tripwire refused both, because neither carried an ``entity_id`` predicate.
    """
    engine, entity_a, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a):
        crossed = session.execute(
            update(Widget).where(Widget.id == 2).values(name="crossed"),
            execution_options=WRITE_OPTIONS,
        )
        assert crossed.rowcount == 0
        inside = session.execute(
            update(Widget).where(Widget.id == 1).values(name="scoped"),
            execution_options=WRITE_OPTIONS,
        )
        assert inside.rowcount == 1
        session.commit()
    assert violations() == ()


def test_enforce_a_write_naming_another_entity_updates_zero_rows(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The defect the tripwire used to miss: a predicate naming entity B.

    A predicate on ``Widget.entity_id == entity_b`` satisfied the old
    "a predicate exists" check while scoped to A.  The injected criteria is
    ANDed with it, so the statement now matches zero rows.
    """
    engine, entity_a, entity_b = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a):
        result = session.execute(
            update(Widget)
            .where(Widget.entity_id == entity_b, Widget.id == 2)
            .values(name="crossed"),
            execution_options=WRITE_OPTIONS,
        )
        assert result.rowcount == 0
        session.commit()

    with Session(engine) as session, entity_scope(entity_b):
        assert session.get(Widget, 2).name == "b-one"


def test_enforce_a_delete_naming_another_entity_deletes_zero_rows(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, entity_a, entity_b = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a):
        result = session.execute(
            delete(Widget).where(Widget.entity_id == entity_b, Widget.id == 2),
            execution_options=WRITE_OPTIONS,
        )
        assert result.rowcount == 0
        session.commit()

    with Session(engine) as session, entity_scope(entity_b):
        assert session.get(Widget, 2) is not None


def test_enforce_rejects_a_write_it_cannot_scope(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A model with no ``entity_id`` gives the listener nothing to constrain."""
    engine, entity_a, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a), pytest.raises(
        UnscopedQuery, match="cannot be applied"
    ):
        session.execute(
            update(Sprocket).where(Sprocket.id == 1).values(name="nope"),
            execution_options=WRITE_OPTIONS,
        )


def test_enforce_allows_a_predicated_update(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, entity_a, entity_b = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a):
        result = session.execute(
            update(Widget)
            .where(Widget.entity_id == entity_a, Widget.id == 1)
            .values(name="scoped"),
            execution_options=WRITE_OPTIONS,
        )
        assert result.rowcount == 1
        session.commit()
    with Session(engine) as session, entity_scope(entity_a):
        assert session.get(Widget, 1).name == "scoped"
    with Session(engine) as session, entity_scope(entity_b):
        assert session.get(Widget, 2).entity_id == entity_b
    assert violations() == ()


def test_enforce_allows_a_predicated_delete(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, entity_a, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    with Session(engine) as session, entity_scope(entity_a):
        result = session.execute(
            delete(Widget).where(Widget.entity_id == entity_a, Widget.id == 1),
            execution_options=WRITE_OPTIONS,
        )
        assert result.rowcount == 1
        session.commit()
    assert violations() == ()


def test_log_bounds_an_unpredicated_write_to_the_scope(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Log mode injects the scope too, so the cross-entity write does not land.

    It records nothing: the statement was scopable, so it is not a violation.
    """
    engine, entity_a, entity_b = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    with Session(engine) as session, entity_scope(entity_a):
        result = session.execute(
            update(Widget).where(Widget.id == 2).values(name="crossed"),
            execution_options=WRITE_OPTIONS,
        )
        assert result.rowcount == 0
        session.commit()

    with Session(engine) as session, entity_scope(entity_b):
        assert session.get(Widget, 2).name == "b-one"

    assert violations() == ()


def test_log_records_a_write_with_no_scope(db, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    with Session(engine) as session:
        session.execute(
            delete(Gadget).where(Gadget.id == 2), execution_options=WRITE_OPTIONS
        )
    recorded = violations()
    assert len(recorded) == 1
    assert recorded[0].kind == "write"
    assert "no entity scope" in recorded[0].reason


# ---------------------------------------------------------------------------
# Criterion 8 -- the mode is read at call time, and a typo fails loud
# ---------------------------------------------------------------------------


def test_scope_mode_is_read_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    assert scope_mode() == "log"
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    assert scope_mode() == "enforce"
    monkeypatch.delenv("ENTITY_SCOPE_MODE")
    # T6 moved the default from ``off`` to ``log``: the moment requests bind a
    # real entity, a default that ignores it discards the only evidence about
    # which queries are still unscoped.  ``off`` remains available and remains
    # a total no-op -- it is simply no longer what a deployment gets by saying
    # nothing.
    assert scope_mode() == "log"


def test_log_mode_records_are_capped_and_the_overflow_is_counted(
    db, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cap must never hide that it capped.

    ``log`` is a deployment mode as of T6, so the evidence bucket runs in a
    long-lived process.  Unbounded, it would append one row per unscoped
    statement forever, each holding its SQL text -- an unbounded in-process
    buffer is how a diagnostic becomes an outage.  The list stops at the cap;
    ``dropped_violations`` reports the rest.
    """
    engine, _, _ = db
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    monkeypatch.setattr(
        "src.tenancy.scope_enforcement.MAX_RECORDED_VIOLATIONS", 2
    )

    with Session(engine) as session:
        for _ in range(5):
            session.execute(select(Widget)).scalars().all()

    assert len(violations()) == 2
    assert dropped_violations() == 3


def test_scope_mode_rejects_an_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforced")
    with pytest.raises(ValueError, match="enforced"):
        scope_mode()


def test_entity_scope_restores_the_previous_value() -> None:
    outer = uuid.uuid4()
    inner = uuid.uuid4()
    with entity_scope(outer):
        assert current_entity_scope.get() == outer
        with entity_scope(inner):
            assert current_entity_scope.get() == inner
        assert current_entity_scope.get() == outer
    assert current_entity_scope.get() is None


def test_entity_scope_restores_after_an_exception() -> None:
    outer = uuid.uuid4()
    with entity_scope(outer):
        with pytest.raises(RuntimeError), entity_scope(uuid.uuid4()):
            raise RuntimeError("boom")
        assert current_entity_scope.get() == outer


# ---------------------------------------------------------------------------
# Criterion 2 -- the real models, statically
# ---------------------------------------------------------------------------

#: The fifteen classes the T3 contract names.
T3_MIXIN_CLASSES: dict[str, str] = {
    "BankRule": "bank_rules",
    "Document": "documents",
    "ReconciliationSession": "reconciliation_sessions",
    "ReconciliationMatch": "reconciliation_matches",
    "RecurringTemplate": "recurring_templates",
    "RecurringTransaction": "recurring_transactions",
    "RecurringInvoice": "recurring_invoices",
    "VatPeriod": "vat_periods",
    "VatReturn": "vat_returns",
    "VatAdjustment": "vat_adjustments",
    "ApprovalRequest": "approval_requests",
    "ApprovalStep": "approval_steps",
    "ReportTemplate": "report_templates",
    "ScheduledReport": "scheduled_reports",
    "ChatMemoryTurn": "chat_memory_turns",
}

#: T3b (054) -- the six T3's module-level audit missed.
T3B_MIXIN_CLASSES: dict[str, str] = {
    "BankTransaction": "bank_transactions",
    "CreditNote": "credit_notes",
    "InvoiceLine": "invoice_lines",
    "LedgerOutbox": "ledger_outbox",
    "Posting": "postings",
    "VATLine": "vat_lines",
}

#: Point 6 -- the stock ledger. Both tables are one entity's stock, and the
#: request binding must filter them exactly like every other ledger table.
P6_MIXIN_CLASSES: dict[str, str] = {
    "InventoryItem": "inventory_items",
    "StockMovement": "stock_movements",
}

#: Every class carrying the mixin: 15 + 6 + 2 = 23.
MIXIN_CLASSES: dict[str, str] = {
    **T3_MIXIN_CLASSES,
    **T3B_MIXIN_CLASSES,
    **P6_MIXIN_CLASSES,
}

#: The six that legitimately stay unscoped, and why, restated so a future
#: "fix" has to argue with the contract instead of a comment.
REMAINING_UNSCOPED: dict[str, str] = {
    "ApprovalSettings": "approval_settings",
    "BugReport": "bug_reports",
    "Entity": "entities",
    "SandboxRedemption": "sandbox_redemptions",
    "TaxJurisdiction": "tax_jurisdictions",
    "User": "users",
}


def _real_models() -> dict[str, type]:
    import src.models  # noqa: F401 -- importing the package registers every model
    import src.models.ledger_outbox  # noqa: F401 -- not re-exported by src.models
    from src.config.database import Base

    return {mapper.class_.__name__: mapper.class_ for mapper in Base.registry.mappers}


def test_every_listed_model_has_entity_id() -> None:
    models = _real_models()
    assert set(MIXIN_CLASSES) <= set(models)
    for name, table in MIXIN_CLASSES.items():
        cls = models[name]
        assert issubclass(cls, EntityScoped), f"{name} does not inherit EntityScoped"
        assert cls.__table__.name == table
        column = cls.__table__.c.entity_id
        assert column.nullable is True
        assert [fk.target_fullname for fk in column.foreign_keys] == ["entities.id"]
        assert [fk.ondelete for fk in column.foreign_keys] == ["SET NULL"]
        assert f"ix_{table}_entity_id" in {index.name for index in cls.__table__.indexes}


def test_mixin_is_on_exactly_the_listed_models() -> None:
    models = _real_models()
    scoped = {name for name, cls in models.items() if issubclass(cls, EntityScoped)}
    assert len(MIXIN_CLASSES) == 23  # 15 from T3 + 6 from T3b + 2 from P6
    assert scoped == set(MIXIN_CLASSES)


def test_approval_settings_is_not_entity_scoped() -> None:
    models = _real_models()
    settings = models["ApprovalSettings"]
    assert not issubclass(settings, EntityScoped)
    assert "entity_id" not in settings.__table__.columns


# ---------------------------------------------------------------------------
# Criterion 1 -- migration 053
# ---------------------------------------------------------------------------


def _module_constants(path: Path) -> dict[str, object]:
    """Return the literal top-level assignments of a Python module."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    constants: dict[str, object] = {}
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            try:
                constants[node.target.id] = ast.literal_eval(node.value)
            except ValueError:
                continue
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            try:
                constants[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                continue
    return constants


def test_migration_053_declares_the_head_and_the_tables() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    constants = _module_constants(MIGRATION)

    assert constants["revision"] == "053"
    assert constants["down_revision"] == "052"
    assert tuple(constants["TABLES"]) == tuple(T3_MIXIN_CLASSES.values())

    assert "ADD COLUMN entity_id UUID" in source
    assert "fk_{table}_entity_id_entities" in source
    assert "CREATE INDEX ix_{table}_entity_id" in source
    # The backfill is guarded by "exactly one entity", never a guess.
    assert "(SELECT count(*) FROM entities) = 1" in source


def test_migration_057_is_the_head() -> None:
    """065 (integration credentials) revises 064, and no migration revises 065.

    (A source-only "set difference" head check is unreliable here: migration
    014 spells its revision ``014_contacts_other_type``.  The authoritative
    ``alembic heads`` check is the offline compile test in
    ``test_tenancy_attribution.py``; this one guards the link in the chain that
    T5a, T5b, T6b and each later slice moved -- each time a new slice extends
    the head, the last link must move with it.)
    """
    revisions: set[str] = set()
    parents: set[str] = set()
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        constants = _module_constants(path)
        revision = constants.get("revision")
        if not isinstance(revision, str):
            continue
        revisions.add(revision)
        down_revision = constants.get("down_revision")
        if isinstance(down_revision, str):
            parents.add(down_revision)
        elif isinstance(down_revision, (tuple, list)):
            parents.update(down_revision)
    assert {"052", "053", "054", "055", "056", "057", "058", "059", "060", "061", "062", "063", "064", "065"} <= revisions
    assert "054" in parents  # 055 revises it
    assert "055" in parents  # 056 revises it
    assert "056" in parents  # 057 revises it
    assert "057" in parents  # 058 revises it
    assert "058" in parents  # 059 revises it
    assert "059" in parents  # 060 revises it
    assert "060" in parents  # 061 revises it
    assert "061" in parents  # 062 revises it
    assert "062" in parents  # 063 revises it
    assert "063" in parents  # 064 revises it
    assert "064" in parents  # 065 revises it
    assert "065" not in parents


def test_migration_053_compiles_offline() -> None:
    """The 052 -> 053 step renders 15 ADD COLUMN statements with no database.

    A range (``052:053``), not ``head``: the pre-T3 chain already fails offline
    at migration 038, which calls ``op.get_bind()`` -- a pre-existing limit of
    this slice, not of 053.
    """
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "052:053", "--sql"],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("ADD COLUMN entity_id") == 15
    assert "approval_settings" not in result.stdout


# ---------------------------------------------------------------------------
# T3b -- migration 054 and the six ledger tables
# ---------------------------------------------------------------------------


def test_migration_054_names_exactly_the_six_remaining_tables() -> None:
    source = MIGRATION_054.read_text(encoding="utf-8")
    constants = _module_constants(MIGRATION_054)

    assert constants["revision"] == "054"
    assert constants["down_revision"] == "053"
    tables = tuple(constants["TABLES"])
    assert tables == tuple(T3B_MIXIN_CLASSES.values())
    assert len(tables) == 6

    # The six that legitimately stay unscoped are never named as tables.
    for excluded in REMAINING_UNSCOPED.values():
        assert excluded not in tables, excluded

    assert "ADD COLUMN entity_id UUID" in source
    assert "fk_{table}_entity_id_entities" in source
    assert "CREATE INDEX ix_{table}_entity_id" in source
    assert "(SELECT count(*) FROM entities) = 1" in source


def test_migration_054_compiles_offline_for_the_053_054_range() -> None:
    """The 053 -> 054 step renders exactly 6 ADD COLUMN statements, no database."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "053:054", "--sql"],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("ADD COLUMN entity_id") == 6
    for excluded in REMAINING_UNSCOPED.values():
        if excluded == "entities":
            continue  # the FK target is named in every ADD CONSTRAINT
        assert f"ALTER TABLE {excluded}" not in result.stdout, excluded
