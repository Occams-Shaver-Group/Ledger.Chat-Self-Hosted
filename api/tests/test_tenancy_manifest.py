"""Tests for the T2 route-isolation declarations and the golden manifest.

These assert success criteria 1-6 of ``docs/contracts/T2-route-declarations.md`` against the
real source tree.  Nothing here imports the FastAPI app: the inventory and the generator are
both pure ``ast`` over source files, so this runs without a database, credentials or a
migrated schema.

The route count is always computed from the tree.  It is never hardcoded: a hardcoded count
would turn "a route was added" into a test failure about the number rather than the missing
declaration, and would have to be edited precisely when the manifest should be reviewed.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from src.tenancy import Isolation, isolated, scan

API_DIR = Path(__file__).resolve().parents[1]
MANIFEST_PATH = API_DIR / "tests" / "fixtures" / "route_manifest.json"
SCRIPT = API_DIR / "scripts" / "isolation_manifest.py"

# The blessed public set.  This list is deliberately hardcoded: a route becoming public, or a
# public route disappearing, must be a reviewed edit to this file -- never a silent
# consequence of a decorator change.  Expected shape per the contract: health, auth login,
# auth register, the invite accept route (T5b), entities setup-options, sandbox redeem, the
# bug-report routes, and the chat websocket.
BLESSED_PUBLIC: list[tuple[str, str]] = [
    ("GET", "/health"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/register"),
    ("POST", "/api/v1/auth/invites/accept"),
    ("GET", "/api/v1/entities/setup-options"),
    ("POST", "/api/v1/sandbox/redeem"),
    ("POST", "/api/v1/bug-reports"),
    ("GET", "/api/v1/bug-reports/{report_id}"),
    ("GET", "/api/v1/bug-reports/{report_id}/screenshot"),
    ("WS", "/api/v1/ws/chat/{session_id}"),
]

MANIFEST_KEYS = {
    "module",
    "function",
    "method",
    "path",
    "auth",
    "scope",
    "perm_module",
    "access",
}

_SNAKE_CASE = re.compile(r"^[a-z][a-z0-9_]*$")
_READ_METHODS = frozenset({"GET", "HEAD", "WS"})

# ---------------------------------------------------------------------------
# The contract taxonomy, restated independently of the tree
#
# The manifest is generated from whatever the decorators say, so ``--write`` alone would
# bless a wrong scope.  This table is a second, hardcoded statement of T2's taxonomy:
# ``perm_module -> (scope, auth)``.  A module whose contract row is split by route keeps the
# row's general case here and lists the named exceptions in ``TAXONOMY_OVERRIDES``.  Every
# manifest entry must conform; a scope outside these pairs cannot be blessed.
# ---------------------------------------------------------------------------

TAXONOMY: dict[str, tuple[str, str]] = {
    "admin": ("self", "authenticated"),
    "approval_settings": ("tenant", "authenticated"),
    "approvals": ("entity:required", "authenticated"),
    "auth": ("self", "authenticated"),
    "bank": ("entity:required", "authenticated"),
    "bank_rules": ("entity:required", "authenticated"),
    "bills": ("entity:required", "authenticated"),
    "bug_reports": ("tenant", "public"),
    "chat": ("entity:required", "authenticated"),
    "coa": ("entity:required", "authenticated"),
    "contacts": ("entity:required", "authenticated"),
    "credentials": ("self", "authenticated"),
    "documents": ("entity:required", "authenticated"),
    "entities": ("tenant", "authenticated"),
    "formance_reports": ("entity:required", "authenticated"),
    "fx": ("entity:required", "authenticated"),
    "health": ("none", "public"),
    "invoices": ("entity:required", "authenticated"),
    "inventory": ("entity:required", "authenticated"),
    "ledger_outbox": ("entity:required", "authenticated"),
    "mtd": ("entity:required", "authenticated"),
    "orchestrator": ("entity:required", "authenticated"),
    "reconciliation": ("entity:required", "authenticated"),
    "recurring": ("entity:required", "authenticated"),
    "reports": ("entity:required", "authenticated"),
    "sandbox": ("tenant", "public"),
    "tax": ("entity:required", "authenticated"),
    "tools": ("entity:optional", "authenticated"),
    "transactions": ("entity:required", "authenticated"),
    "vat": ("entity:required", "authenticated"),
}

# The rows the contract names separately: auth register/login/accept are public, entities
# setup-options is public, and the chat websocket is public.  Keyed by (perm_module, path)
# so an unrelated route cannot inherit the exception.
TAXONOMY_OVERRIDES: dict[tuple[str, str], tuple[str, str]] = {
    ("auth", "/api/v1/auth/register"): ("self", "public"),
    ("auth", "/api/v1/auth/login"): ("self", "public"),
    ("auth", "/api/v1/auth/invites/accept"): ("self", "public"),
    ("entities", "/api/v1/entities/setup-options"): ("tenant", "public"),
    ("chat", "/api/v1/ws/chat/{session_id}"): ("entity:required", "public"),
    # T8 matrix finding: this route takes the entity in the PATH and queries
    # entity_tax_registrations, an entity-scoped table. It declared ``tenant``
    # -- correct by its own predicate, but unbound, so ``enforce`` would have
    # raised on its query. Once the binding learned to read a path parameter,
    # the honest declaration became ``entity:required``.
    ("entities", "/api/v1/entities/{entity_id}/tax-registrations"): (
        "entity:required",
        "authenticated",
    ),
    # CONTRACT-KEYS-2: the credential vault's company-key routes bind an entity
    # (``X-Entity-Id`` or ``entity_id``) and are owner/admin-only. The catalog,
    # the user routes and the user audit keep the module's ``self`` row.
    ("credentials", "/api/v1/admin/credentials/entity"): (
        "entity:required",
        "authenticated",
    ),
    ("credentials", "/api/v1/admin/credentials/entity/{credential_id}"): (
        "entity:required",
        "authenticated",
    ),
    ("credentials", "/api/v1/admin/credentials/audit/entity"): (
        "entity:required",
        "authenticated",
    ),
}

# There is no access exception: GET⇒read holds for every route.  Invitation
# administration is declared under the ``admin`` module (read=admin), so the
# listing is admin-gated by the ordinary matrix rule rather than by a GET
# route that claims to be a write.


# ---------------------------------------------------------------------------
# Helpers and fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def inventory():
    return scan(API_DIR)


@pytest.fixture(scope="module")
def manifest() -> list[dict[str, object]]:
    return json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))


def _run(
    *args: str,
    manifest_path: Path | None = None,
    root: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCRIPT), *args]
    if manifest_path is not None:
        command += ["--manifest", str(manifest_path)]
    if root is not None:
        command += ["--root", str(root)]
    return subprocess.run(
        command,
        cwd=API_DIR,
        capture_output=True,
        text=True,
        check=False,
    )


def _write_source(root: Path, relative: str, text: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _clean_undeclared_tree(root: Path) -> None:
    """A minimal, error-free API tree whose only route has no ``isolated`` decorator."""
    _write_source(root, "src/__init__.py", "")
    _write_source(root, "src/routes/__init__.py", "")
    _write_source(root, "src/index.py", "")
    _write_source(
        root,
        "src/routes/alpha.py",
        '''"""Alpha routes."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/alpha")


@router.get("/open")
async def open_endpoint() -> None:
    ...
''',
    )


def _write_manifest(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _route(inventory, method: str, path: str):
    matches = [
        route for route in inventory.routes if route.method == method and route.path == path
    ]
    assert len(matches) == 1, f"expected one route {method} {path}, got {matches}"
    return matches[0]


# ---------------------------------------------------------------------------
# Criterion 1: every route declares its isolation, and the count comes from the tree
# ---------------------------------------------------------------------------


def test_every_route_carries_an_isolation_declaration(inventory) -> None:
    assert inventory.routes, "the scan found no routes at all"
    undeclared = [route for route in inventory.routes if not route.has_isolation_decl]
    assert undeclared == []
    # Computed from the tree, never from a literal: the two sides must agree.
    assert len([r for r in inventory.routes if r.has_isolation_decl]) == len(inventory.routes)


def test_every_declaration_has_all_four_fields(inventory) -> None:
    for route in inventory.routes:
        assert route.auth in {"public", "authenticated"}, route
        assert route.declared_scope in {
            "none",
            "self",
            "tenant",
            "entity:required",
            "entity:optional",
        }, route
        assert route.scope == route.declared_scope
        assert route.perm_module, route
        assert _SNAKE_CASE.match(route.perm_module), route
        assert route.access in {"read", "write"}, route


def test_access_follows_the_method(inventory) -> None:
    for route in inventory.routes:
        expected = "read" if route.method in _READ_METHODS else "write"
        assert route.access == expected, (route.method, route.path, route.access)


def test_inventory_exposes_the_declaration_fields_via_as_json(inventory) -> None:
    from src.tenancy import as_json

    payload = as_json(inventory)
    assert len(payload["routes"]) == len(inventory.routes)
    for entry in payload["routes"]:
        assert {"auth", "scope", "perm_module", "access"} <= set(entry)
        assert entry["scope"] == entry["declared_scope"]
        assert entry["module"].endswith(".py")


def test_every_real_route_declares_in_order(inventory) -> None:
    # Every route: ``@isolated`` must sit below the route decorator and next to the def.
    assert inventory.routes
    out_of_order = [route for route in inventory.routes if route.decl_order_ok is not True]
    assert out_of_order == [], out_of_order


def test_out_of_order_decorator_is_reported(tmp_path: Path) -> None:
    root = tmp_path / "api"
    _write_source(root, "src/__init__.py", "")
    _write_source(root, "src/routes/__init__.py", "")
    _write_source(root, "src/index.py", "")
    _write_source(
        root,
        "src/routes/alpha.py",
        '''"""Alpha routes."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/alpha")


@isolated(auth="authenticated", scope="tenant", module="alpha", access="read")
@router.get("/wrong")
async def wrong() -> None:
    ...


@router.get("/right")
@isolated(auth="authenticated", scope="tenant", module="alpha", access="read")
async def right() -> None:
    ...
''',
    )

    inventory = scan(root)
    assert inventory.errors == ()
    routes = {route.function: route for route in inventory.routes}
    # Above the route decorator the keywords still parse, but FastAPI registers the function
    # the route decorator returns without this metadata: the placement must be reported bad.
    assert routes["wrong"].has_isolation_decl is True
    assert routes["wrong"].decl_order_ok is False
    assert routes["right"].decl_order_ok is True


# ---------------------------------------------------------------------------
# Contract taxonomy exceptions (the rows the table singles out)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "auth", "scope", "perm_module"),
    [
        ("GET", "/health", "public", "none", "health"),
        ("POST", "/api/v1/auth/register", "public", "self", "auth"),
        ("POST", "/api/v1/auth/login", "public", "self", "auth"),
        ("GET", "/api/v1/auth/me", "authenticated", "self", "auth"),
        ("GET", "/api/v1/entities/setup-options", "public", "tenant", "entities"),
        ("GET", "/api/v1/entities/", "authenticated", "tenant", "entities"),
        ("POST", "/api/v1/approvals/", "authenticated", "entity:required", "approvals"),
        ("GET", "/api/v1/approval-settings/", "authenticated", "tenant", "approval_settings"),
        ("POST", "/api/v1/tools/execute", "authenticated", "entity:optional", "tools"),
        ("POST", "/api/v1/bug-reports", "public", "tenant", "bug_reports"),
        ("POST", "/api/v1/sandbox/redeem", "public", "tenant", "sandbox"),
        ("POST", "/api/v1/chat/message", "authenticated", "entity:required", "chat"),
        ("WS", "/api/v1/ws/chat/{session_id}", "public", "entity:required", "chat"),
        ("GET", "/api/v1/documents/", "authenticated", "entity:required", "documents"),
        ("POST", "/api/v1/transactions/", "authenticated", "entity:required", "transactions"),
        ("GET", "/api/v1/invoices/", "authenticated", "entity:required", "invoices"),
    ],
)
def test_declared_taxonomy(
    inventory,
    method: str,
    path: str,
    auth: str,
    scope: str,
    perm_module: str,
) -> None:
    route = _route(inventory, method, path)
    assert (route.auth, route.scope, route.perm_module) == (auth, scope, perm_module)


def test_manifest_conforms_to_the_contract_taxonomy(manifest) -> None:
    modules = {entry["perm_module"] for entry in manifest}
    assert modules == set(TAXONOMY), (
        f"manifest modules missing from TAXONOMY: {modules - set(TAXONOMY)}; "
        f"TAXONOMY modules missing from manifest: {set(TAXONOMY) - modules}"
    )
    seen = {(entry["perm_module"], entry["path"]) for entry in manifest}
    assert set(TAXONOMY_OVERRIDES) <= seen, "a TAXONOMY_OVERRIDES row has no manifest entry"

    for entry in manifest:
        key = (entry["perm_module"], entry["path"])
        expected = TAXONOMY_OVERRIDES.get(key, TAXONOMY[entry["perm_module"]])
        assert (entry["scope"], entry["auth"]) == expected, entry


def test_manifest_access_follows_the_method(manifest) -> None:
    for entry in manifest:
        expected = "read" if entry["method"] in _READ_METHODS else "write"
        assert entry["access"] == expected, entry


# ---------------------------------------------------------------------------
# Criterion 2: the manifest equals the tree exactly
# ---------------------------------------------------------------------------


def test_manifest_matches_the_tree_byte_for_byte(tmp_path: Path) -> None:
    generated = tmp_path / "route_manifest.json"
    result = _run("--write", manifest_path=generated)
    assert result.returncode == 0, result.stderr
    assert generated.read_bytes() == MANIFEST_PATH.read_bytes()


def test_manifest_entry_count_equals_the_inventory(inventory, manifest) -> None:
    assert len(manifest) == len(inventory.routes)
    assert len(manifest) > 0


def test_manifest_entries_have_the_contract_shape(manifest) -> None:
    for entry in manifest:
        assert set(entry) == MANIFEST_KEYS, entry
        assert entry["auth"] and entry["scope"] and entry["perm_module"] and entry["access"]


def test_manifest_entries_are_unique_and_module_sorted(manifest) -> None:
    modules = [entry["module"] for entry in manifest]
    assert modules == sorted(modules)
    identities = [
        (entry["module"], entry["function"], entry["method"], entry["path"])
        for entry in manifest
    ]
    assert len(identities) == len(set(identities)), "duplicate manifest entry"


def test_manifest_module_is_a_path_and_perm_module_is_a_matrix_name(inventory, manifest) -> None:
    # ``module`` is the source file; ``perm_module`` is the permission-matrix name T3/T4 feed
    # to ``require_module_access``.  Confusing them makes every lookup miss and deny.
    from src.tenancy import as_json

    entries = list(manifest) + [
        entry for entry in as_json(inventory)["routes"] if entry["has_isolation_decl"]
    ]
    for entry in entries:
        assert entry["module"].startswith("src/"), entry
        assert entry["module"].endswith(".py"), entry
        assert entry["perm_module"] and entry["perm_module"] != entry["module"], entry
        assert _SNAKE_CASE.match(entry["perm_module"]), entry
        assert "/" not in entry["perm_module"], entry
        assert "scope" in entry, entry


def test_check_passes_on_the_committed_manifest() -> None:
    result = _run("--check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "OK" in result.stdout


# ---------------------------------------------------------------------------
# Criterion 6: --check fails on any disagreement; --write is deterministic
# ---------------------------------------------------------------------------


def test_check_fails_when_a_manifest_entry_is_removed(
    tmp_path: Path, manifest: list[dict[str, object]]
) -> None:
    broken = tmp_path / "route_manifest.json"
    _write_manifest(broken, manifest[:-1])
    result = _run("--check", manifest_path=broken)
    assert result.returncode == 1
    assert "STALE" in result.stderr
    assert result.stdout.strip(), "a stale manifest must print a diff"


def test_check_fails_when_an_extra_entry_is_added(
    tmp_path: Path, manifest: list[dict[str, object]]
) -> None:
    extra = dict(manifest[0])
    extra["function"] = "ghost_route"
    extra["path"] = "/api/v1/ghost"
    broken = tmp_path / "route_manifest.json"
    _write_manifest(broken, [*manifest, extra])
    result = _run("--check", manifest_path=broken)
    assert result.returncode == 1


def test_check_fails_when_a_declaration_changes(
    tmp_path: Path, manifest: list[dict[str, object]]
) -> None:
    tampered = [dict(entry) for entry in manifest]
    tampered[0]["access"] = "write" if tampered[0]["access"] == "read" else "read"
    broken = tmp_path / "route_manifest.json"
    _write_manifest(broken, tampered)
    result = _run("--check", manifest_path=broken)
    assert result.returncode == 1
    assert "access" in result.stdout


def test_check_fails_when_the_manifest_is_missing(tmp_path: Path) -> None:
    result = _run("--check", manifest_path=tmp_path / "absent.json")
    assert result.returncode == 1
    assert "missing manifest" in result.stderr


def test_write_is_deterministic(tmp_path: Path) -> None:
    first = tmp_path / "first.json"
    second = tmp_path / "second.json"
    assert _run("--write", manifest_path=first).returncode == 0
    assert _run("--write", manifest_path=second).returncode == 0
    assert first.read_bytes() == second.read_bytes()


def test_write_and_check_refuse_an_undeclared_route(tmp_path: Path) -> None:
    root = tmp_path / "api"
    _clean_undeclared_tree(root)
    target = tmp_path / "route_manifest.json"
    target.write_text("sentinel\n", encoding="utf-8")

    result = _run("--write", manifest_path=target, root=root)
    assert result.returncode == 1
    assert "no isolation declaration" in result.stderr
    assert "/api/v1/alpha/open" in result.stderr
    assert "src/routes/alpha.py" in result.stderr
    assert target.read_text(encoding="utf-8") == "sentinel\n", (
        "--write must refuse rather than bless a null entry"
    )

    check = _run("--check", manifest_path=target, root=root)
    assert check.returncode == 1
    assert "no isolation declaration" in check.stderr
    assert "/api/v1/alpha/open" in check.stderr


# ---------------------------------------------------------------------------
# Criterion 3: the public set is the blessed list
# ---------------------------------------------------------------------------


def test_public_set_is_the_blessed_set(inventory) -> None:
    actual = [
        (route.method, route.path) for route in inventory.routes if route.auth == "public"
    ]
    assert sorted(actual) == sorted(BLESSED_PUBLIC)
    assert len(set(BLESSED_PUBLIC)) == len(BLESSED_PUBLIC), "the blessed list has duplicates"


def test_manifest_public_set_is_the_blessed_set(manifest) -> None:
    actual = [
        (entry["method"], entry["path"]) for entry in manifest if entry["auth"] == "public"
    ]
    assert sorted(actual) == sorted(BLESSED_PUBLIC)


# ---------------------------------------------------------------------------
# Criterion 4: the decorator is a no-op at runtime
# ---------------------------------------------------------------------------


def test_decorator_returns_the_same_function_object() -> None:
    def dummy() -> str:
        """A dummy docstring."""
        return "ok"

    decorated = isolated(
        auth="authenticated",
        scope="entity:required",
        module="invoices",
        access="read",
    )(dummy)

    assert decorated is dummy
    assert decorated.__name__ == "dummy"
    assert decorated.__doc__ == "A dummy docstring."
    assert decorated() == "ok"
    assert decorated.__isolation__ == Isolation(
        auth="authenticated",
        scope="entity:required",
        module="invoices",
        access="read",
    )


def test_decorator_records_the_defaults() -> None:
    def dummy() -> None:
        ...

    decorated = isolated(auth="authenticated", scope="tenant")(dummy)
    assert decorated.__isolation__.module is None
    assert decorated.__isolation__.access == "read"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"auth": "root", "scope": "tenant"},
        {"auth": "public", "scope": "global"},
        {"auth": "public", "scope": "none", "access": "admin"},
    ],
)
def test_decorator_rejects_values_outside_the_taxonomy(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        isolated(**kwargs)
