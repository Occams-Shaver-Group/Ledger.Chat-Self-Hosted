"""T5a: actor attribution -- mixin, context, modes, session hook, request path.

The behavioural tests run on **in-memory SQLite** with synthetic models and a
tiny declarative base, so they need no Postgres and cannot be influenced by the
application's schema.  The contract's static criteria -- the real models'
``created_by`` and migration 055 -- are asserted separately at the bottom, and
criterion 9 is proved against a standalone FastAPI app (never ``src.index``,
which builds a database engine at import).
"""

from __future__ import annotations

import ast
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, String, Table, create_engine, select
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import StaticPool

from src.middleware.auth import get_current_user
from src.middleware.permissions import PermissionRoute
from src.tenancy.attribution import (
    AttributedMixin,
    AttributionViolation,
    MissingActor,
    actor_scope,
    attribution_mode,
    clear_violations,
    current_actor,
    violations,
)
from src.tenancy.scope import isolated

API_DIR = Path(__file__).resolve().parents[1]
MIGRATION = API_DIR / "alembic" / "versions" / "055_actor_attribution.py"
VERSIONS_DIR = API_DIR / "alembic" / "versions"

#: The four tables of the contract, and nothing else.
ATTRIBUTED_TABLES = ("credit_notes", "invoices", "postings", "transactions")


# ---------------------------------------------------------------------------
# Synthetic models on a Base of their own
# ---------------------------------------------------------------------------


class AttributionBase(DeclarativeBase):
    """A base that shares nothing with the application's ``Base``."""


#: ``AttributedMixin`` names ``users.id``; the tiny metadata needs that table
#: or the FK cannot resolve at ``create_all`` time.
Table("users", AttributionBase.metadata, Column("id", PgUUID(as_uuid=True), primary_key=True))


class BookedTransaction(AttributedMixin, AttributionBase):
    __tablename__ = "transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


class BookedPosting(AttributedMixin, AttributionBase):
    __tablename__ = "postings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


class BookedInvoice(AttributedMixin, AttributionBase):
    __tablename__ = "invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


class BookedCreditNote(AttributedMixin, AttributionBase):
    __tablename__ = "credit_notes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


class Unattributed(AttributionBase):
    """Deliberately *not* attributed: the hook must leave it alone."""

    __tablename__ = "unattributed"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


ATTRIBUTED_MODELS = (BookedTransaction, BookedPosting, BookedInvoice, BookedCreditNote)


@pytest.fixture(autouse=True)
def _clean_attribution(monkeypatch: pytest.MonkeyPatch):
    """Start every test with no mode override, no actor and no violations."""
    monkeypatch.delenv("ATTRIBUTION_MODE", raising=False)
    current_actor.set(None)
    clear_violations()
    yield
    clear_violations()
    current_actor.set(None)


@pytest.fixture
def engine():
    db = create_engine("sqlite://")
    AttributionBase.metadata.create_all(db)
    yield db
    db.dispose()


def _session(engine) -> Session:
    """A session whose committed rows can be read after the block exits."""
    return Session(engine, expire_on_commit=False)


def _add(session: Session, model, **kwargs) -> object:
    obj = model(name=kwargs.pop("name", "row"), **kwargs)
    session.add(obj)
    return obj


# ---------------------------------------------------------------------------
# Criterion 3 -- an actor present in log mode stamps every attributed type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ATTRIBUTED_MODELS, ids=lambda m: m.__tablename__)
def test_criterion_3_actor_stamps_each_type(engine, monkeypatch, model) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    actor = uuid.uuid4()

    with _session(engine) as session, actor_scope(actor):
        row = _add(session, model)
        session.commit()

    assert row.created_by == actor
    assert violations() == ()  # a stamped row is not a violation


def test_criterion_3_the_hook_is_not_reached_by_models_without_the_mixin(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "enforce")
    with _session(engine) as session, actor_scope(uuid.uuid4()):
        row = _add(session, Unattributed)
        session.commit()

    assert not hasattr(Unattributed, "created_by")
    assert row.name == "row"


# ---------------------------------------------------------------------------
# Criterion 4 -- an explicit created_by always wins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ATTRIBUTED_MODELS, ids=lambda m: m.__tablename__)
def test_criterion_4_explicit_value_wins_in_log_mode(engine, monkeypatch, model) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    actor, historic = uuid.uuid4(), uuid.uuid4()

    with _session(engine) as session, actor_scope(actor):
        row = _add(session, model, created_by=historic)
        session.commit()

    assert row.created_by == historic


def test_criterion_4_explicit_value_wins_in_enforce_mode_with_no_actor(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "enforce")
    historic = uuid.uuid4()

    with _session(engine) as session:
        row = _add(session, BookedPosting, created_by=historic)
        session.commit()  # no actor, but the importer knew the historic one

    assert row.created_by == historic
    assert violations() == ()


# ---------------------------------------------------------------------------
# Criterion 5 -- no actor in log mode: written NULL, one violation recorded
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ATTRIBUTED_MODELS, ids=lambda m: m.__tablename__)
def test_criterion_5_no_actor_logs_one_violation_and_writes_null(engine, monkeypatch, model) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")

    with _session(engine) as session:
        row = _add(session, model)
        session.commit()

    assert row.created_by is None
    recorded = violations()
    assert len(recorded) == 1
    assert isinstance(recorded[0], AttributionViolation)
    assert recorded[0].model == model.__name__
    assert recorded[0].table == model.__tablename__


def test_criterion_5_one_violation_per_row(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    with _session(engine) as session:
        session.add_all([BookedTransaction(name="a"), BookedPosting(name="b")])
        session.commit()

    assert [(v.model, v.table) for v in violations()] == [
        ("BookedTransaction", "transactions"),
        ("BookedPosting", "postings"),
    ]


def test_clear_violations_forgets_the_evidence(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    with _session(engine) as session:
        _add(session, BookedInvoice)
        session.commit()

    assert len(violations()) == 1
    clear_violations()
    assert violations() == ()


# ---------------------------------------------------------------------------
# Criterion 6 -- no actor in enforce mode: the flush raises, naming the model
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", ATTRIBUTED_MODELS, ids=lambda m: m.__tablename__)
def test_criterion_6_enforce_raises_naming_the_model(engine, monkeypatch, model) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "enforce")

    with _session(engine) as session:
        _add(session, model)
        with pytest.raises(MissingActor) as excinfo:
            session.commit()
        session.rollback()

    assert model.__name__ in str(excinfo.value)
    assert model.__tablename__ in str(excinfo.value)
    assert violations() == ()  # enforce raises instead of recording

    with _session(engine) as check:
        assert check.execute(select(model)).scalars().all() == []


def test_enforce_does_not_raise_when_an_actor_is_present(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "enforce")
    actor = uuid.uuid4()
    with _session(engine) as session, actor_scope(actor):
        row = _add(session, BookedTransaction)
        session.commit()

    assert row.created_by == actor


# ---------------------------------------------------------------------------
# Criterion 7 -- off: nothing stamped, nothing recorded, nobody asked
# ---------------------------------------------------------------------------


def test_criterion_7_off_stamps_nothing_even_with_an_actor(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "off")

    with _session(engine) as session, actor_scope(uuid.uuid4()):
        row = _add(session, BookedTransaction)
        session.commit()

    assert row.created_by is None
    assert violations() == ()


def test_criterion_7_off_records_nothing_with_no_actor(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "off")

    with _session(engine) as session:
        row = _add(session, BookedTransaction)
        session.commit()

    assert row.created_by is None
    assert violations() == ()


def test_criterion_7_off_suppresses_the_enforce_raise(engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "off")

    with _session(engine) as session:
        _add(session, BookedPosting)
        session.commit()  # would raise in enforce

    assert violations() == ()


# ---------------------------------------------------------------------------
# Criterion 8 -- actor_scope resets on exit, including on exception
# ---------------------------------------------------------------------------


def test_criterion_8_actor_scope_resets_on_exit() -> None:
    actor = uuid.uuid4()
    assert current_actor.get() is None
    with actor_scope(actor):
        assert current_actor.get() == actor
    assert current_actor.get() is None


def test_criterion_8_actor_scope_resets_on_exception() -> None:
    actor = uuid.uuid4()
    with pytest.raises(RuntimeError), actor_scope(actor):
        assert current_actor.get() == actor
        raise RuntimeError("handler blew up")
    assert current_actor.get() is None


def test_criterion_8_nested_scopes_unwind_in_order() -> None:
    outer, inner = uuid.uuid4(), uuid.uuid4()
    with actor_scope(outer):
        with actor_scope(inner):
            assert current_actor.get() == inner
        assert current_actor.get() == outer
    assert current_actor.get() is None


def test_actor_scope_accepts_none_to_clear_the_actor() -> None:
    with actor_scope(uuid.uuid4()):
        with actor_scope(None):
            assert current_actor.get() is None
        assert current_actor.get() is not None


# ---------------------------------------------------------------------------
# The mode switch itself
# ---------------------------------------------------------------------------


def test_attribution_mode_defaults_to_log(monkeypatch) -> None:
    monkeypatch.delenv("ATTRIBUTION_MODE", raising=False)
    assert attribution_mode() == "log"


@pytest.mark.parametrize("mode", ["off", "log", "enforce"])
def test_attribution_mode_reads_the_environment_at_call_time(monkeypatch, mode) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", mode)
    assert attribution_mode() == mode


def test_unknown_attribution_mode_raises_naming_it(monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "yolo")
    with pytest.raises(ValueError) as excinfo:
        attribution_mode()
    assert "yolo" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Criterion 9 -- a request authenticated as X stamps X (synthetic app)
# ---------------------------------------------------------------------------


def _user() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email="owner@example.com",
        role="owner",
        is_active=True,
    )


def _build_request_app(engine):
    """A standalone app: one authenticated write, one public read, no src.index."""
    user = _user()
    router = APIRouter(route_class=PermissionRoute)

    @router.post("/probe/create")
    @isolated(auth="authenticated", scope="tenant", module="transactions", access="write")
    def create_row(name: str) -> dict[str, str | None]:
        observed = current_actor.get()
        with _session(engine) as session:
            row = BookedTransaction(name=name)
            session.add(row)
            session.commit()
            return {
                "actor": None if observed is None else str(observed),
                "created_by": None if row.created_by is None else str(row.created_by),
            }

    @router.get("/probe/public")
    @isolated(auth="public", scope="none")
    async def public_probe() -> dict[str, str | None]:
        return {"actor": None if current_actor.get() is None else str(current_actor.get())}

    app = FastAPI(route_class=PermissionRoute)
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: user
    return app, router, user


@pytest.fixture
def request_engine():
    # One shared connection across the TestClient thread and the endpoint's
    # threadpool worker; a default sqlite:// pool would hand each thread its own
    # empty in-memory database.
    db = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    AttributionBase.metadata.create_all(db)
    yield db
    db.dispose()


def test_criterion_9_the_caller_is_stamped_on_the_row(request_engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    app, _, user = _build_request_app(request_engine)

    response = TestClient(app).post("/probe/create", params={"name": "created by request"})

    assert response.status_code == 200, response.text
    assert response.json()["actor"] == str(user.id)
    assert response.json()["created_by"] == str(user.id)
    with _session(request_engine) as session:
        assert session.execute(select(BookedTransaction)).scalars().one().created_by == user.id


def test_criterion_9_the_actor_is_reset_after_the_request(request_engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    app, _, _ = _build_request_app(request_engine)

    assert TestClient(app).post("/probe/create", params={"name": "x"}).status_code == 200
    assert current_actor.get() is None

    # A second request is a separate actor scope, not a continuation.
    assert TestClient(app).post("/probe/create", params={"name": "y"}).status_code == 200
    assert current_actor.get() is None


def test_criterion_9_public_routes_get_no_actor_and_no_dependency(request_engine, monkeypatch) -> None:
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    app, router, _ = _build_request_app(request_engine)

    public_route = next(route for route in router.routes if route.path == "/probe/public")
    assert public_route.dependencies == []

    response = TestClient(app).get("/probe/public")
    assert response.status_code == 200, response.text
    assert response.json() == {"actor": None}


def test_off_mode_request_installs_no_actor(request_engine, monkeypatch) -> None:
    # ``PERMISSION_MODE=off`` appends nothing, so no user is resolved and no
    # actor is installed; the handler still sees None rather than a stale id.
    monkeypatch.setenv("ATTRIBUTION_MODE", "log")
    monkeypatch.setenv("PERMISSION_MODE", "off")
    app, router, _ = _build_request_app(request_engine)

    authenticated_route = next(route for route in router.routes if route.path == "/probe/create")
    assert authenticated_route.dependencies == []

    response = TestClient(app).post("/probe/create", params={"name": "x"})
    assert response.status_code == 200, response.text
    assert response.json() == {"actor": None, "created_by": None}
    assert current_actor.get() is None


# ---------------------------------------------------------------------------
# Criterion 1 -- migration 055: the four tables, no others, compiles offline
# ---------------------------------------------------------------------------


def _module_constants(path: Path) -> dict[str, object]:
    """Read the module-level literal assignments of a migration file."""
    constants: dict[str, object] = {}
    for node in ast.parse(path.read_text(encoding="utf-8")).body:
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


def test_criterion_1_migration_names_exactly_the_four_tables() -> None:
    source = MIGRATION.read_text(encoding="utf-8")
    constants = _module_constants(MIGRATION)

    assert constants["revision"] == "055"
    assert constants["down_revision"] == "054"
    tables = tuple(constants["TABLES"])
    assert tables == ATTRIBUTED_TABLES
    assert len(tables) == 4

    assert "ADD COLUMN created_by UUID" in source
    assert "fk_{table}_created_by_users" in source
    assert "REFERENCES users(id) ON DELETE SET NULL" in source
    assert "CREATE INDEX ix_{table}_created_by" in source
    assert "DROP COLUMN IF EXISTS created_by" in source
    # No backfill: there is no actor to invent.
    assert "UPDATE " not in source


def test_criterion_1_only_056_revises_055() -> None:
    """T5a's migration is followed by exactly one child, T5b's 056.

    When T5a landed nothing revised 055, so it was the head.  T5b's
    ``056_user_invites`` now sits directly on it.  The invariant worth keeping
    is that 055 does not branch: a second child would fork the chain and make
    ``alembic upgrade head`` ambiguous.
    """
    revisions: set[str] = set()
    children: dict[str, set[str]] = {}
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        constants = _module_constants(path)
        revision = constants.get("revision")
        if not isinstance(revision, str):
            continue
        revisions.add(revision)
        down_revision = constants.get("down_revision")
        if isinstance(down_revision, str):
            parents: list[str] = [down_revision]
        elif isinstance(down_revision, (tuple, list)):
            parents = list(down_revision)
        else:
            parents = []
        for parent in parents:
            children.setdefault(parent, set()).add(revision)
    assert children.get("055") == {"056"}, children.get("055")
    assert "054" in revisions


def test_criterion_1_migration_compiles_offline_for_the_054_055_range() -> None:
    """The 054 -> 055 step renders exactly 4 ADD COLUMN statements, no database."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "054:055", "--sql"],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("ADD COLUMN created_by") == 4
    for table in ATTRIBUTED_TABLES:
        assert f"ALTER TABLE {table} ADD COLUMN created_by" in result.stdout
        assert f"UPDATE {table} " not in result.stdout  # no backfill


# ---------------------------------------------------------------------------
# Criterion 2 -- the real models expose created_by; nothing else gained it
# ---------------------------------------------------------------------------


def test_criterion_2_the_four_real_models_expose_created_by() -> None:
    from src.models.invoice import CreditNote, Invoice
    from src.models.transaction import Posting, Transaction

    for model in (Transaction, Posting, Invoice, CreditNote):
        column = model.__table__.c.created_by
        assert column.nullable is True, model.__name__
        (fk,) = column.foreign_keys
        assert fk.target_fullname == "users.id"
        assert fk.ondelete == "SET NULL"
        index_names = {index.name for index in model.__table__.indexes}
        assert f"ix_{model.__tablename__}_created_by" in index_names, model.__name__


def test_criterion_2_nothing_else_gained_the_column() -> None:
    import src.models  # noqa: F401  -- registers every model on the real Base
    from src.config.database import Base
    from src.models.inventory import InventoryItem, StockMovement
    from src.models.invoice import CreditNote, Invoice
    from src.models.transaction import Posting, Transaction

    # Point 6 added the two stock tables to the attributed set: who received
    # or issued stock is as much a financial fact as who wrote the invoice.
    attributed = {
        Transaction,
        Posting,
        Invoice,
        CreditNote,
        InventoryItem,
        StockMovement,
    }
    offenders = sorted(
        mapper.class_.__name__
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, AttributedMixin) and mapper.class_ not in attributed
    )
    assert offenders == []

    # ``Entity.created_by`` predates T5a (FK to users, NOT NULL, RESTRICT) and
    # is not an ``AttributedMixin`` model; it must not be mistaken for one.
    from src.models.entity import Entity

    assert not issubclass(Entity, AttributedMixin)


def test_criterion_2_entity_id_declarations_are_unchanged() -> None:
    """Adding the mixin must not disturb T3's column on the same models."""
    from src.models.invoice import CreditNote, Invoice
    from src.models.transaction import Posting, Transaction

    expected = {
        Transaction: "entities.id",
        Posting: "entities.id",
        Invoice: "entities.id",
        CreditNote: "entities.id",
    }
    for model, target in expected.items():
        (fk,) = model.__table__.c.entity_id.foreign_keys
        assert fk.target_fullname == target, model.__name__
