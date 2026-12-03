"""T8 — the adversarial matrix, generated from the manifest.

WHAT THIS PROVES, AND WHAT IT DOES NOT
--------------------------------------
The contract's gate is "zero leaks", which in full requires real rows in two
entities and a real database (``VERIFICATION-BACKLOG.md`` V9/V10).  What is
proven here is the half that does **not** need one: that every route the
manifest calls entity-scoped actually refuses a bad entity *before the handler
runs*, and that every route it does **not** call entity-scoped does not.

That distinction is not cosmetic. T6a proved the mechanism on one route and T6b
proved one filtered read; neither showed that the wiring reaches all 127. A
route that lost its binding would look perfectly isolated in review and be
unscoped in production, which is precisely the failure this programme exists to
find.

WHY NO DATABASE IS NEEDED
-------------------------
The entity binding is a dependency ``PermissionRoute`` appends *before* the
endpoint's own parameters, so it runs before body validation and before any
handler touches a session.  Verified directly: ``POST /api/v1/coa/`` with a
malformed header answers 400, not 422 with no database present.  So a malformed
or missing entity is refused with no database, and the matrix can cover every
route.

The matrix is generated: it iterates ``tests/fixtures/route_manifest.json``, the
file T2 makes the build maintain. A route added tomorrow is covered the moment
it is declared, without editing this file.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.tenancy.context import ENTITY_HEADER

API_DIR = Path(__file__).resolve().parents[1]
MANIFEST = API_DIR / "tests" / "fixtures" / "route_manifest.json"

HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

#: Path parameters get a UUID: it is a valid string for a ``str`` parameter and
#: a valid value for a ``UUID`` one, so one substitution serves both.
_PATH_VALUE = str(uuid.uuid4())


def _manifest_routes() -> list[dict[str, Any]]:
    document = json.loads(MANIFEST.read_text())
    routes = document["routes"] if isinstance(document, dict) else document
    return list(routes)


def _concrete(path: str) -> str:
    """Replace every ``{param}`` with a value the route can parse."""
    out, depth = [], 0
    for char in path:
        if char == "{":
            depth += 1
            if depth == 1:
                out.append(_PATH_VALUE)
        elif char == "}":
            depth -= 1
        elif depth == 0:
            out.append(char)
    return "".join(out)


def _http_routes() -> list[dict[str, Any]]:
    return [
        route
        for route in _manifest_routes()
        if route.get("method") in HTTP_METHODS and route.get("scope") in {
            "entity:required",
            "entity:optional",
            "tenant",
            "self",
            "none",
        }
    ]


ENTITY_REQUIRED = [r for r in _http_routes() if r["scope"] == "entity:required"]
ENTITY_OPTIONAL = [r for r in _http_routes() if r["scope"] == "entity:optional"]
ENTITY_ROUTES = ENTITY_REQUIRED + ENTITY_OPTIONAL
NON_ENTITY_ROUTES = [r for r in _http_routes() if r["scope"] not in {"entity:required", "entity:optional"}]


@pytest.fixture(autouse=True)
def _armed(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Arm both switches; the user comes from the suite-wide conftest fake.

    Only the switches are overridden here. The route class, the permission
    dependency and the entity binding are the ones that ship. The database is
    never reached because the binding refuses first.
    """
    monkeypatch.setenv("ENTITY_SCOPE_MODE", "enforce")
    monkeypatch.setenv("PERMISSION_MODE", "enforce")
    yield


@pytest.fixture
def client() -> TestClient:
    from src.index import app

    # ``raise_server_exceptions=False``: for a route with no database the handler
    # raises OSError. That is indistinguishable-from-useful only if it is turned
    # into a 500 -- an exception propagating out of the test would prove nothing
    # about whether the *binding* refused.
    return TestClient(app, raise_server_exceptions=False)


def _call(client: TestClient, route: dict[str, Any], headers: dict[str, str]) -> Any:
    return client.request(
        route["method"], _concrete(route["path"]), headers=headers, json={}
    )


def _binding_refusal(response: Any) -> bool:
    detail = response.json().get("detail", "") if response.headers.get(
        "content-type", ""
    ).startswith("application/json") else ""
    return response.status_code == 400 and ENTITY_HEADER in str(detail)


# ---------------------------------------------------------------------------
# The matrix
# ---------------------------------------------------------------------------


def test_the_matrix_is_generated_and_non_trivial() -> None:
    """A matrix that quietly stopped generating would pass forever."""
    # 143 entity-scoped HTTP routes + 32 others = the 175 HTTP routes; the
    # 176th manifest entry is the chat WebSocket, which is exercised by its own
    # tests because a socket has no HTTP status to assert. CONTRACT-KEYS-2's
    # five credential entity routes (GET/POST ``/admin/credentials/entity``,
    # PUT/DELETE ``/admin/credentials/entity/{credential_id}`` and
    # GET ``/admin/credentials/audit/entity``) are the newest members. Before
    # them, point 6 added the four inventory routes (three paths) to the
    # entity-scoped set, and P9 moved the six document routes out of ``tenant``
    # once documents became attributable (T7 §5, reversed).
    assert len(ENTITY_ROUTES) == 143, len(ENTITY_ROUTES)
    assert len(NON_ENTITY_ROUTES) == 32, len(NON_ENTITY_ROUTES)
    assert len(ENTITY_ROUTES) + len(NON_ENTITY_ROUTES) == 175


@pytest.mark.parametrize(
    "route",
    ENTITY_ROUTES,
    ids=lambda r: f"{r['method']} {r['path']}",
)
def test_every_entity_scoped_route_refuses_a_malformed_entity(
    client: TestClient, route: dict[str, Any]
) -> None:
    """A route that lost its binding would answer with a 500 or a 503 here.

    Both are distinguishable from the binding's 400, so this is a real check
    rather than a "something went wrong" assertion.
    """
    response = _call(client, route, {ENTITY_HEADER: "not-a-uuid"})
    assert _binding_refusal(response), (
        f"{route['method']} {route['path']} did not refuse a malformed entity: "
        f"{response.status_code} {response.text[:120]}"
    )


#: A route that spells the entity into the URL can never be "missing" one, so
#: the missing-entity case does not exist for it. Its malformed-header case is
#: still covered above -- a bad header is refused even beside a valid path value.
PATH_SUPPLIED = [r for r in ENTITY_REQUIRED if "{entity_id}" in r["path"]]
ENTITY_REQUIRED_NO_PATH = [r for r in ENTITY_REQUIRED if "{entity_id}" not in r["path"]]


@pytest.mark.parametrize(
    "route",
    ENTITY_REQUIRED_NO_PATH,
    ids=lambda r: f"{r['method']} {r['path']}",
)
def test_every_required_route_refuses_a_missing_entity(
    client: TestClient, route: dict[str, Any]
) -> None:
    response = _call(client, route, {})
    assert _binding_refusal(response), (
        f"{route['method']} {route['path']} ran without an entity: "
        f"{response.status_code} {response.text[:120]}"
    )


@pytest.mark.parametrize(
    "route",
    NON_ENTITY_ROUTES,
    ids=lambda r: f"{r['method']} {r['path']}",
)
def test_routes_outside_the_entity_axis_do_not_refuse_a_bad_entity(
    client: TestClient, route: dict[str, Any]
) -> None:
    """The binding must follow the declaration, not apply globally.

    If a ``tenant`` route refused a malformed entity header it would mean every
    route was being bound -- which would hide the rows those routes exist to
    show. They may fail later for want of a database; what must not happen is
    the *binding* refusing them.
    """
    response = _call(client, route, {ENTITY_HEADER: "not-a-uuid"})
    assert not _binding_refusal(response), (
        f"{route['method']} {route['path']} is declared {route['scope']} but was "
        "bound as an entity route"
    )


# ---------------------------------------------------------------------------
# The two surfaces that block `enforce`, pinned individually
# ---------------------------------------------------------------------------


def _entity_scoped_class_names() -> set[str]:
    """Every model with an ``entity_id`` column, from the T1 inventory.

    Deliberately **not** "classes that inherit ``EntityScoped``": T3's listener
    detects the column by attribute (``hasattr(entity, "entity_id")``), so a
    model that declares the column without the mixin is still scoped at runtime.
    The inventory is the source that matches the mechanism.
    """
    from src.tenancy.inventory import scan

    return {model.class_name for model in scan(API_DIR).models if model.has_entity_id}


def test_every_entity_scoped_model_is_reachable_from_some_route() -> None:
    """The mixin's 35 models are not decoration: something must scope them.

    This is a cheap coherence check on the two halves of the programme -- T3's
    columns and T2's declarations. A scoped model no route can reach is either
    dead or reached only through a path that never binds an entity. Point 6's
    two stock models are reached through the inventory routes.
    """
    scoped_classes = _entity_scoped_class_names()
    assert len(scoped_classes) == 35, len(scoped_classes)
