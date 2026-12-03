"""T4: permission enforcement derived from each route's isolation declaration.

These tests build tiny standalone FastAPI apps with decorated synthetic routes
carrying real :class:`~src.tenancy.scope.Isolation` values.  They never import
``src.index`` (the app builds a database engine); the real tree is checked by an
AST scan instead of by constructing it.

Success criteria 1-8 of ``docs/contracts/T4-permissions.md`` are asserted here.
"""

from __future__ import annotations

import ast
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from src.middleware.auth import (
    MODULE_PERMISSIONS,
    check_module_permission,
    get_current_user,
    strict_module_permission,
)
from src.middleware.permissions import (
    PermissionRoute,
    clear_would_be_denials,
    permission_mode,
    would_be_denials,
)
from src.tenancy.scope import isolated

API_DIR = Path(__file__).resolve().parents[1]
MANIFEST_PATH = API_DIR / "tests" / "fixtures" / "route_manifest.json"

#: Modules exercised by the role matrix.  ``admin`` is now a declared module
#: too (invitation administration), and criterion 6 names it explicitly.
MATRIX_MODULES = (
    "transactions",
    "reports",
    "invoices",
    "bank",
    "admin",
    "ledger_outbox",
    "entities",
    "approvals",
    "auth",
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _user(role: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        email=f"{role}@example.com",
        role=role,
        is_active=True,
    )


def _as_role(app: FastAPI, role: str) -> None:
    """Override the auth dependency for this app only (conftest's app is separate)."""
    app.dependency_overrides[get_current_user] = lambda: _user(role)


def _build_app(monkeypatch: pytest.MonkeyPatch, mode: str | None = None) -> FastAPI:
    """One app with a read+write probe per module in ``MATRIX_MODULES``."""
    if mode is None:
        monkeypatch.delenv("PERMISSION_MODE", raising=False)
    else:
        monkeypatch.setenv("PERMISSION_MODE", mode)

    router = APIRouter(route_class=PermissionRoute)

    for module in MATRIX_MODULES:

        def _register(module: str = module) -> None:
            @router.get(f"/probe/{module}")
            @isolated(auth="authenticated", scope="tenant", module=module, access="read")
            async def read_probe() -> dict[str, bool]:
                return {"ok": True}

            @router.post(f"/probe/{module}")
            @isolated(auth="authenticated", scope="tenant", module=module, access="write")
            async def write_probe() -> dict[str, bool]:
                return {"ok": True}

        _register()

    app = FastAPI(route_class=PermissionRoute)
    app.include_router(router)
    return app


def _status(client: TestClient, app: FastAPI, role: str, method: str, module: str) -> int:
    _as_role(app, role)
    response = client.request(method, f"/probe/{module}")
    return response.status_code


# ---------------------------------------------------------------------------
# Criterion 1 — the matrix covers every module the manifest declares
# ---------------------------------------------------------------------------


def test_matrix_covers_every_declared_perm_module() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    declared = {entry["perm_module"] for entry in manifest}
    matrix = set(MODULE_PERMISSIONS)

    assert len(declared) == 30, sorted(declared - matrix)
    assert not declared - matrix, "module declared by a route but missing from MODULE_PERMISSIONS"

    # Both directions now agree exactly: every matrix row is declared by at
    # least one route, ``admin`` included.  Any extra row is a forgotten rename
    # and fails here.
    extra = matrix - declared
    assert extra == set(), f"matrix rows no declared route covers: {sorted(extra)}"

    for module, row in MODULE_PERMISSIONS.items():
        assert set(row) == {"read", "write"}, module


def test_strict_lookup_names_the_missing_module() -> None:
    assert strict_module_permission("bills") == {"read": "bookkeeper", "write": "bookkeeper"}
    with pytest.raises(LookupError) as excinfo:
        strict_module_permission("bils_typo")
    assert "bils_typo" in str(excinfo.value)


def test_check_module_permission_keeps_false_on_unknown() -> None:
    # The historical callers still get a boolean, not an exception.
    assert check_module_permission("owner", "bils_typo", "read") is False


# ---------------------------------------------------------------------------
# Criterion 2 — an unknown module raises at construction, naming the module
# ---------------------------------------------------------------------------


def test_unknown_declared_module_raises_at_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERMISSION_MODE", raising=False)
    router = APIRouter(route_class=PermissionRoute)

    with pytest.raises(LookupError) as excinfo:

        @router.get("/unknown-module")
        @isolated(auth="authenticated", scope="tenant", module="bils_typo", access="read")
        async def unknown_module() -> dict[str, bool]:
            return {"ok": True}

    assert "bils_typo" in str(excinfo.value)
    assert isinstance(excinfo.value, LookupError)


def test_unknown_module_raises_even_when_mode_is_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # A typo must not wait for enforcement to be armed before it is visible.
    monkeypatch.setenv("PERMISSION_MODE", "off")
    router = APIRouter(route_class=PermissionRoute)

    with pytest.raises(LookupError) as excinfo:

        @router.get("/unknown-module-off")
        @isolated(auth="authenticated", scope="tenant", module="bils_typo", access="write")
        async def unknown_module_off() -> dict[str, bool]:
            return {"ok": True}

    assert "bils_typo" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Criterion 3 — every APIRouter(...) / FastAPI(...) in src passes route_class
# ---------------------------------------------------------------------------


def _constructions() -> list[tuple[str, ast.Call]]:
    found: list[tuple[str, ast.Call]] = []
    for path in sorted((API_DIR / "src").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            else:
                continue
            if name in {"APIRouter", "FastAPI"}:
                found.append((str(path.relative_to(API_DIR)), node))
    return found


def test_every_router_and_app_is_constructed_with_permission_route() -> None:
    constructions = _constructions()
    # The tree has 29 routers + the app; a scan that finds nothing is a bug in
    # the scanner, not a pass.
    assert len(constructions) >= 30, len(constructions)

    routers = [
        (relative, node)
        for relative, node in constructions
        if getattr(node.func, "id", "") == "APIRouter"
    ]
    apps = [
        (relative, node)
        for relative, node in constructions
        if getattr(node.func, "id", "") == "FastAPI"
    ]
    assert routers, "no APIRouter constructions found"
    assert len(apps) == 1, apps

    offenders: list[str] = []
    for relative, node in routers:
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        value = keywords.get("route_class")
        if not (isinstance(value, ast.Name) and value.id == "PermissionRoute"):
            offenders.append(f"{relative}:{node.lineno}")
    assert not offenders, "route_class=PermissionRoute missing at: " + ", ".join(offenders)

    # FastAPI has no ``route_class`` constructor parameter (it only ever
    # worked through deprecated ``**extra`` tolerance; newer releases reject
    # it). The app's router is what builds its routes, so the invariant is
    # the assignment on ``app.router``.
    index_tree = ast.parse((API_DIR / "src" / "index.py").read_text(encoding="utf-8"))
    assignment = any(
        isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Attribute)
            and target.attr == "route_class"
            and isinstance(target.value, ast.Attribute)
            and target.value.attr == "router"
            for target in node.targets
        )
        and isinstance(node.value, ast.Name)
        and node.value.id == "PermissionRoute"
        for node in ast.walk(index_tree)
    )
    assert assignment, "app.router.route_class = PermissionRoute is missing"


# ---------------------------------------------------------------------------
# Criteria 4-6 — the role matrix on representative modules
# ---------------------------------------------------------------------------


ROLE_CASES: list[tuple[str, str, str, int]] = [
    # (module, access, role, expected)
    ("transactions", "write", "viewer", 403),      # criterion 4
    ("transactions", "write", "bookkeeper", 403),  # criterion 5
    ("transactions", "write", "accountant", 200),
    ("transactions", "write", "owner", 200),
    ("transactions", "read", "viewer", 200),
    ("reports", "read", "viewer", 200),            # criterion 4: viewer can read reports
    ("invoices", "read", "viewer", 403),           # deliberately no viewer read
    ("invoices", "read", "bookkeeper", 200),
    ("bank", "write", "viewer", 403),
    ("bank", "write", "bookkeeper", 200),          # criterion 5: bookkeeper may write bank
    ("admin", "write", "accountant", 403),         # criterion 6
    ("admin", "write", "owner", 200),
    ("admin", "read", "viewer", 403),              # invite listing: admin module, read
    ("admin", "read", "admin", 200),
    ("ledger_outbox", "write", "accountant", 403),
    ("ledger_outbox", "write", "owner", 200),
    ("entities", "write", "accountant", 403),
    ("entities", "write", "owner", 200),
    ("approvals", "write", "bookkeeper", 403),     # drafting is not the control
    ("approvals", "write", "accountant", 200),
    ("auth", "read", "viewer", 200),               # self-service route (/auth/me)
    ("auth", "read", "admin", 200),
]


@pytest.mark.parametrize(("module", "access", "role", "expected"), ROLE_CASES)
def test_role_matrix(
    monkeypatch: pytest.MonkeyPatch, module: str, access: str, role: str, expected: int
) -> None:
    app = _build_app(monkeypatch, mode="enforce")
    method = "GET" if access == "read" else "POST"
    assert _status(TestClient(app), app, role, method, module) == expected


def test_viewer_gets_200_on_the_real_auth_me_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """The self-service route, not a probe: viewer GET /api/v1/auth/me is 200.

    ``auth`` mixes self-service (``/me``) with administration (``/users*``).
    Its read level must therefore be viewer, while the administrative routes
    keep their own ``require_role(owner, admin)`` / ``require_role(owner)``
    guards.  This mounts the real router so the declaration and the handler are
    the ones that ship.
    """
    monkeypatch.delenv("PERMISSION_MODE", raising=False)
    from src.models.user import User
    from src.routes.auth import router as auth_router

    now = datetime.now(timezone.utc)
    viewer = User(
        id=uuid.uuid4(),
        email="viewer@example.com",
        hashed_password="hashed",
        display_name="Viewer",
        role="viewer",
        is_active=True,
        created_at=now,
        updated_at=now,
    )

    app = FastAPI(route_class=PermissionRoute)
    app.include_router(auth_router)
    app.dependency_overrides[get_current_user] = lambda: viewer

    response = TestClient(app).get("/api/v1/auth/me")
    assert response.status_code == 200
    assert response.json()["role"] == "viewer"


# ---------------------------------------------------------------------------
# Criterion 7 — log records and allows; off neither records nor denies
# ---------------------------------------------------------------------------


def test_log_mode_records_the_would_be_denial_and_allows(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_would_be_denials()
    app = _build_app(monkeypatch, mode="log")
    client = TestClient(app)

    assert _status(client, app, "viewer", "POST", "transactions") == 200

    denials = would_be_denials()
    assert len(denials) == 1
    denial = denials[0]
    assert (denial.module, denial.access, denial.role) == ("transactions", "write", "viewer")
    assert denial.path == "/probe/transactions"

    # A role the matrix allows is not recorded.
    assert _status(client, app, "accountant", "POST", "transactions") == 200
    assert len(would_be_denials()) == 1


def test_off_mode_neither_records_nor_denies(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_would_be_denials()
    app = _build_app(monkeypatch, mode="off")
    client = TestClient(app)

    assert _status(client, app, "viewer", "POST", "transactions") == 200
    assert would_be_denials() == ()


def test_enforce_mode_does_not_need_the_recording_list(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_would_be_denials()
    app = _build_app(monkeypatch, mode="enforce")

    assert _status(TestClient(app), app, "viewer", "POST", "transactions") == 403
    assert would_be_denials() == ()


def test_permission_mode_defaults_to_enforce_and_rejects_unknown_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERMISSION_MODE", raising=False)
    assert permission_mode() == "enforce"

    monkeypatch.setenv("PERMISSION_MODE", "yolo")
    with pytest.raises(ValueError) as excinfo:
        permission_mode()
    assert "yolo" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Criterion 8 — public routes work with no token; undeclared routes are inert
# ---------------------------------------------------------------------------


def test_public_route_needs_no_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERMISSION_MODE", raising=False)
    router = APIRouter(route_class=PermissionRoute)

    @router.get("/public-health")
    @isolated(auth="public", scope="none", module="health", access="read")
    async def public_health() -> dict[str, str]:
        return {"status": "ok"}

    app = FastAPI(route_class=PermissionRoute)
    app.include_router(router)

    # No dependency override anywhere: a token, if one were required, would 401.
    response = TestClient(app).get("/public-health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert router.routes[0].dependencies == []


def test_route_without_a_declaration_is_a_normal_route(monkeypatch: pytest.MonkeyPatch) -> None:
    # This is what keeps FastAPI's own /docs, /openapi.json and /redoc working
    # when the app is constructed with route_class=PermissionRoute.
    monkeypatch.setenv("PERMISSION_MODE", "enforce")
    router = APIRouter(route_class=PermissionRoute)

    @router.get("/bare")
    async def bare() -> dict[str, bool]:
        return {"ok": True}

    app = FastAPI(route_class=PermissionRoute)
    app.include_router(router)

    assert TestClient(app).get("/bare").status_code == 200
    assert router.routes[0].dependencies == []
