"""T6 entity context binding: the request decides the scope T3 filters by.

These mount ``PermissionRoute`` over synthetic endpoints carrying each of the
five declared scopes, so the declaration->dependency wiring is the real one
(``PermissionRoute.__init__``) and not a hand-built dependency list.

The claim under test is narrow and checkable: *the declaration decides whether
an entity is bound*.  Nothing here asserts that any query is filtered -- that
is T3's listener, already covered by ``test_tenancy_scope.py``.  What is new is
the value the listener reads.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, String, Table, select
from sqlalchemy.dialects.postgresql import UUID as PgUUID
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.pool import StaticPool

from src.config.database import get_db
from src.middleware.auth import get_current_user
from src.middleware.permissions import PermissionRoute
from src.models.user import User
from src.tenancy.context import (
    ENTITY_HEADER,
    ENTITY_QUERY_PARAM,
    ENTITY_SCOPES,
    bind_entity_scope,
)
from src.tenancy.scope import SCOPE_VALUES, isolated
from src.tenancy.scope_enforcement import EntityScoped, current_entity_scope

API_DIR = Path(__file__).resolve().parents[1]
MANIFEST = API_DIR / "tests" / "fixtures" / "route_manifest.json"

ENTITY = uuid.uuid4()
OTHER_ENTITY = uuid.uuid4()

SCOPES: tuple[str, ...] = ("none", "self", "tenant", "entity:required", "entity:optional")


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


def _owner() -> User:
    now = datetime.now(timezone.utc)
    return User(
        id=uuid.uuid4(),
        email="owner@example.com",
        hashed_password="hashed",
        display_name="Owner",
        role="owner",
        is_active=True,
        created_at=now,
        updated_at=now,
    )


def _build_app() -> FastAPI:
    """One endpoint per declared scope, each reporting the scope it saw.

    The handler returns ``current_entity_scope.get()`` rather than asserting
    inside itself: a wrong binding must still answer, so the failure is a diff
    in the body and not a 500 that could be confused with a handler bug.
    """
    router = APIRouter(route_class=PermissionRoute)

    for scope in SCOPES:
        # The path is the scope, so a failure names itself.
        path = f"/probe/{scope.replace(':', '-')}"

        async def probe(request: Request, _scope: str = scope) -> dict[str, Any]:
            entity = current_entity_scope.get()
            return {"scope": _scope, "entity": None if entity is None else str(entity)}

        probe.__name__ = f"probe_{scope.replace(':', '_')}"
        probe.__isolation__ = None  # replaced by the decorator below
        # ``@isolated`` validates the declaration at import time, so a typo in
        # this table fails here rather than producing a silently unbound probe.
        declared = isolated(auth="authenticated", scope=scope, module="coa", access="read")(probe)
        router.add_api_route(path, declared, methods=["GET"])

    app = FastAPI()
    app.router.route_class = PermissionRoute
    app.include_router(router)
    app.dependency_overrides[get_current_user] = _owner
    return app


def _get(
    monkeypatch: pytest.MonkeyPatch,
    scope: str,
    *,
    mode: str | None,
    headers: dict[str, str] | None = None,
    params: dict[str, str] | None = None,
) -> Any:
    """GET one probe with ``ENTITY_SCOPE_MODE`` and the given signals."""
    if mode is None:
        monkeypatch.delenv("ENTITY_SCOPE_MODE", raising=False)
    else:
        monkeypatch.setenv("ENTITY_SCOPE_MODE", mode)

    client = TestClient(_build_app())
    return client.get(
        f"/probe/{scope.replace(':', '-')}",
        headers=headers or {},
        params=params or {},
    )


# ---------------------------------------------------------------------------
# off — T3's contract that nothing changes until the switch moves
# ---------------------------------------------------------------------------


def test_off_binds_nothing_even_when_the_header_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    """``off`` must not honour the header -- otherwise it is not a no-op."""
    response = _get(monkeypatch, "entity:required", mode="off", headers={ENTITY_HEADER: str(ENTITY)})
    assert response.status_code == 200
    assert response.json()["entity"] is None


def test_off_does_not_refuse_a_required_route_with_no_entity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 400 belongs to ``enforce``; ``off`` is exactly yesterday's behaviour."""
    assert _get(monkeypatch, "entity:required", mode="off").status_code == 200


def test_off_does_not_validate_a_malformed_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """``off`` never reads the header, so a malformed one cannot become a 400."""
    response = _get(monkeypatch, "entity:required", mode="off", headers={ENTITY_HEADER: "not-a-uuid"})
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# log — bind what is given, allow what is missing
# ---------------------------------------------------------------------------


def test_log_binds_the_header(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _get(monkeypatch, "entity:required", mode="log", headers={ENTITY_HEADER: str(ENTITY)})
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)


def test_log_binds_the_query_parameter(monkeypatch: pytest.MonkeyPatch) -> None:
    """The header is new; callers already send the query parameter (F39)."""
    response = _get(monkeypatch, "entity:required", mode="log", params={ENTITY_QUERY_PARAM: str(ENTITY)})
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)


def test_log_allows_a_required_route_with_no_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole point of ``log``: measure before refusing."""
    response = _get(monkeypatch, "entity:required", mode="log")
    assert response.status_code == 200
    assert response.json()["entity"] is None


# ---------------------------------------------------------------------------
# Conflicting signals — refuse, never pick
# ---------------------------------------------------------------------------


def test_agreeing_signals_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _get(
        monkeypatch,
        "entity:required",
        mode="log",
        headers={ENTITY_HEADER: str(ENTITY)},
        params={ENTITY_QUERY_PARAM: str(ENTITY)},
    )
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)


def test_conflicting_signals_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two entities in one request is a bug or a widening attempt. Neither wins."""
    response = _get(
        monkeypatch,
        "entity:required",
        mode="log",
        headers={ENTITY_HEADER: str(ENTITY)},
        params={ENTITY_QUERY_PARAM: str(OTHER_ENTITY)},
    )
    assert response.status_code == 400
    assert "more than one entity" in response.json()["detail"]


@pytest.mark.parametrize("mode", ["log", "enforce"])
def test_a_malformed_header_is_refused(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    response = _get(
        monkeypatch, "entity:required", mode=mode, headers={ENTITY_HEADER: "not-a-uuid"}
    )
    assert response.status_code == 400
    assert ENTITY_HEADER in response.json()["detail"]


def test_a_blank_header_is_absent_not_invalid(monkeypatch: pytest.MonkeyPatch) -> None:
    """A proxy's empty header must not 400 a request that names no entity."""
    response = _get(monkeypatch, "entity:optional", mode="enforce", headers={ENTITY_HEADER: "  "})
    assert response.status_code == 200
    assert response.json()["entity"] is None


# ---------------------------------------------------------------------------
# enforce — a required route with no entity cannot run
# ---------------------------------------------------------------------------


def test_enforce_refuses_a_required_route_with_no_entity(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _get(monkeypatch, "entity:required", mode="enforce")
    assert response.status_code == 400
    assert ENTITY_HEADER in response.json()["detail"]


def test_enforce_binds_when_the_entity_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    response = _get(
        monkeypatch, "entity:required", mode="enforce", headers={ENTITY_HEADER: str(ENTITY)}
    )
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)


def test_enforce_lets_an_optional_route_run_unbound(monkeypatch: pytest.MonkeyPatch) -> None:
    """``entity:optional`` exists for routes that may act across entities.

    ``POST /tools/execute`` is the only one today.  Under ``enforce`` it runs
    unbound, which means its first entity-scoped read raises ``UnscopedQuery``
    -- a real decision that route still needs, and the reason this test pins
    the behaviour instead of leaving it implicit.
    """
    response = _get(monkeypatch, "entity:optional", mode="enforce")
    assert response.status_code == 200
    assert response.json()["entity"] is None


# ---------------------------------------------------------------------------
# The declaration decides — tenant and self are never bound
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scope", ["none", "self", "tenant"])
def test_non_entity_scopes_are_never_bound(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """A ``tenant`` route that honoured a header would hide the rows it exists to list."""
    response = _get(monkeypatch, scope, mode="enforce", headers={ENTITY_HEADER: str(ENTITY)})
    assert response.status_code == 200
    assert response.json()["entity"] is None


def test_bind_entity_scope_rejects_a_non_entity_scope() -> None:
    with pytest.raises(ValueError, match="not an entity scope"):
        bind_entity_scope("tenant")


def test_entity_scopes_are_declared_scope_values() -> None:
    """The two sets must not drift: a typo'd scope would silently bind nothing."""
    assert ENTITY_SCOPES <= SCOPE_VALUES


# ---------------------------------------------------------------------------
# No leak between requests
# ---------------------------------------------------------------------------


def test_the_scope_is_reset_after_each_request(monkeypatch: pytest.MonkeyPatch) -> None:
    """A contextvar left installed would scope whatever the worker served next."""
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    client = TestClient(_build_app())

    first = client.get("/probe/entity-required", headers={ENTITY_HEADER: str(ENTITY)})
    second = client.get("/probe/entity-required")

    assert first.json()["entity"] == str(ENTITY)
    assert second.json()["entity"] is None
    assert current_entity_scope.get() is None


# ---------------------------------------------------------------------------
# Coverage: the manifest is the specification
# ---------------------------------------------------------------------------


def _manifest() -> list[dict[str, Any]]:
    document = json.loads(MANIFEST.read_text())
    return document["routes"] if isinstance(document, dict) else document


def test_the_only_public_entity_scoped_route_is_the_socket() -> None:
    """``PermissionRoute`` binds only on the authenticated path.

    A public route declaring an entity scope would therefore never be bound --
    it would look scoped in the manifest and be unscoped at runtime.  Exactly
    one route has that shape: the chat WebSocket, which authenticates in-band
    (browsers cannot set headers on a socket) and is a different route class,
    so ``PermissionRoute`` never sees it.  It is named here rather than
    filtered out, so a *second* one cannot appear quietly.
    """
    public_scoped = [
        f"{route.get('method')} {route.get('path')}"
        for route in _manifest()
        if route["scope"] in ENTITY_SCOPES and route["auth"] != "authenticated"
    ]
    assert public_scoped == ["WS /api/v1/ws/chat/{session_id}"], public_scoped


def test_the_socket_binds_its_own_entity_scope() -> None:
    """The exemption above is only safe while the socket binds itself.

    ``@websocket_entity_scope`` marks the registered endpoint.  Without it the
    socket's ``entity:required`` declaration is aspirational, and the chat
    surface -- which runs tools -- is the one place in the product where the
    manifest could be lying.
    """
    from src.routes.chat import chat_websocket

    assert getattr(chat_websocket, "__entity_scope_bound__", False), (
        "the chat socket declares entity:required but nothing binds an entity for it"
    )


def test_every_entity_scoped_route_in_the_manifest_is_bound() -> None:
    """A number a reader should be able to check, and to see move.

    144 = the 143 HTTP entity routes plus the chat WebSocket. The five new
    credential entity routes (CONTRACT-KEYS-2: ``/admin/credentials/entity``,
    its ``/{credential_id}`` pair, and ``/admin/credentials/audit/entity``)
    moved it 139 -> 144; before that, P9's six document routes were the newest
    HTTP routes, moved out of ``tenant`` when the owner reversed T7 §5 and
    made documents attributable (it was 133 after point 6's four inventory
    routes, 129 after P3's invoice settlements read, and 127 before the T8
    matrix moved ``/entities/{entity_id}/tax-registrations`` out of ``tenant``
    once the binding learned to read a path parameter).
    """
    scoped = [r for r in _manifest() if r["scope"] in ENTITY_SCOPES]
    assert len(scoped) == 144, len(scoped)
    assert {r["scope"] for r in scoped} == {"entity:required", "entity:optional"}


# ---------------------------------------------------------------------------
# End to end: a request's entity actually filters real rows
# ---------------------------------------------------------------------------
#
# Everything above proves the *binding*; ``test_tenancy_scope.py`` proves the
# *listener*.  Neither alone shows the two meet, and contextvars are exactly
# the mechanism that can silently fail to meet across an async boundary.  This
# drives a real request through a real ``AsyncSession`` against a real (SQLite)
# database, so the claim "entity scoping starts filtering" is observed rather
# than composed from two passing halves.


class _DbBase(DeclarativeBase):
    """A base of its own: the application metadata is Postgres-only."""


Table(
    "entities",
    _DbBase.metadata,
    Column("id", PgUUID(as_uuid=True), primary_key=True),
)


class Row(EntityScoped, _DbBase):
    __tablename__ = "ctx_rows"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), nullable=False)


def _rows_app(engine: AsyncEngine) -> FastAPI:
    """The real route class, the real dependency, a real session."""
    router = APIRouter(route_class=PermissionRoute)

    @router.get("/rows")
    @isolated(auth="authenticated", scope="entity:required", module="coa", access="read")
    async def list_rows(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
        result = await db.execute(select(Row).order_by(Row.name))
        entity = current_entity_scope.get()
        return {
            "names": [row.name for row in result.scalars().all()],
            "entity": None if entity is None else str(entity),
        }

    async def _session() -> AsyncIterator[AsyncSession]:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            yield session

    app = FastAPI()
    app.router.route_class = PermissionRoute
    app.include_router(router)
    app.dependency_overrides[get_db] = _session
    app.dependency_overrides[get_current_user] = _owner
    return app


@pytest.fixture
def rows_engine() -> Any:
    """In-memory SQLite holding two entities' rows plus one legacy (NULL) row."""
    import asyncio

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    async def _seed() -> None:
        async with engine.begin() as connection:
            await connection.run_sync(_DbBase.metadata.create_all)
        async with AsyncSession(engine, expire_on_commit=False) as session:
            session.add_all(
                [
                    Row(name="a-row", entity_id=ENTITY),
                    Row(name="b-row", entity_id=OTHER_ENTITY),
                    Row(name="legacy-row", entity_id=None),
                ]
            )
            await session.commit()

    asyncio.run(_seed())
    yield engine
    asyncio.run(engine.dispose())


def test_a_scoped_request_sees_only_its_own_entity(
    monkeypatch: pytest.MonkeyPatch, rows_engine: Any
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    response = TestClient(_rows_app(rows_engine)).get(
        "/rows", headers={ENTITY_HEADER: str(ENTITY)}
    )

    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)
    assert response.json()["names"] == ["a-row"]


def test_without_a_binding_every_entity_is_visible(
    monkeypatch: pytest.MonkeyPatch, rows_engine: Any
) -> None:
    """The control: the same request in ``off`` sees all three rows.

    Without this, ``test_a_scoped_request_sees_only_its_own_entity`` would pass
    just as well if the filter had removed rows for some unrelated reason.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "off")
    response = TestClient(_rows_app(rows_engine)).get(
        "/rows", headers={ENTITY_HEADER: str(ENTITY)}
    )

    assert response.status_code == 200
    assert response.json()["entity"] is None
    assert response.json()["names"] == ["a-row", "b-row", "legacy-row"]


def test_a_bound_scope_hides_legacy_rows(
    monkeypatch: pytest.MonkeyPatch, rows_engine: Any
) -> None:
    """A real consequence, recorded rather than discovered in production.

    ``entity_id IS NULL`` is the self-hosted/legacy book.  Once a request binds
    an entity, the criteria ``entity_id == scope`` excludes NULL -- which is
    correct for a multi-company tenant and *wrong* for a single-company
    install whose rows predate the column.  A self-hosted deployment must
    therefore stay on ``off``/``log`` with no entity signal, and the risk is
    that a client starts sending one.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    response = TestClient(_rows_app(rows_engine)).get(
        "/rows", headers={ENTITY_HEADER: str(ENTITY)}
    )

    assert "legacy-row" not in response.json()["names"]


def test_an_enforced_route_refuses_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch, rows_engine: Any
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    response = TestClient(_rows_app(rows_engine)).get("/rows")

    assert response.status_code == 400
    assert ENTITY_HEADER in response.json()["detail"]


# ---------------------------------------------------------------------------
# A path parameter named entity_id is a third signal
# ---------------------------------------------------------------------------
#
# Found by the T8 matrix: ``GET /entities/{entity_id}/tax-registrations`` takes
# the entity in the URL. It filtered correctly with its own predicate and never
# leaked, but it bound no scope -- so ``enforce`` would have raised on its query.
# Accepting the path as a signal lets it declare the truth instead of being
# exempted.


def _path_app() -> FastAPI:
    router = APIRouter(route_class=PermissionRoute)

    @router.get("/rows/{entity_id}")
    @isolated(auth="authenticated", scope="entity:required", module="coa", access="read")
    async def by_path(entity_id: str) -> dict[str, Any]:
        return {"entity": str(current_entity_scope.get())}

    app = FastAPI()
    app.router.route_class = PermissionRoute
    app.include_router(router)
    app.dependency_overrides[get_current_user] = _owner
    return app


def test_a_path_entity_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    response = TestClient(_path_app()).get(f"/rows/{ENTITY}")
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)


def test_a_path_entity_satisfies_a_required_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """The whole point: ``entity:required`` and a path value is not "missing"."""
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    response = TestClient(_path_app()).get(f"/rows/{ENTITY}")
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)


def test_a_header_that_disagrees_with_the_path_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three signals, one entity. A differing header is a widening attempt."""
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "log")
    response = TestClient(_path_app()).get(
        f"/rows/{ENTITY}", headers={ENTITY_HEADER: str(OTHER_ENTITY)}
    )
    assert response.status_code == 400
    assert "more than one entity" in response.json()["detail"]


def test_a_header_that_agrees_with_the_path_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    response = TestClient(_path_app()).get(
        f"/rows/{ENTITY}", headers={ENTITY_HEADER: str(ENTITY)}
    )
    assert response.status_code == 200
    assert response.json()["entity"] == str(ENTITY)
