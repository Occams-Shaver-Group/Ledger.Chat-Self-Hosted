"""Tests for the T1 tenancy isolation inventory.

The synthetic tree exercises the scanner's shapes in isolation; the real-tree tests assert the
contract's success criteria 1-6 against ``api/src``.  Nothing here imports the FastAPI app.
"""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest

from src.tenancy import (
    Inventory,
    ModelInfo,
    RouteInfo,
    RouterInfo,
    as_json,
    scan,
    summarise,
)

API_DIR = Path(__file__).resolve().parents[1]

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write(root: Path, relative: str, text: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _build_synthetic_tree(root: Path) -> None:
    _write(root, "src/__init__.py", "")
    _write(root, "src/routes/__init__.py", "")
    _write(root, "src/middleware/__init__.py", "")
    _write(root, "src/models/__init__.py", "")

    _write(
        root,
        "src/routes/alpha.py",
        '''"""Alpha routes."""

from fastapi import APIRouter

from tenancy.decorators import isolated

router = APIRouter(prefix="/api/v1/alpha")


@isolated(auth="authenticated", scope="entity:required")
@router.get("/items")
async def list_items() -> None:
    ...


@router.post("/items")
async def create_item() -> None:
    ...


@router.get("")
async def alpha_root() -> None:
    ...


@isolated
@router.put("/bare")
async def bare_declaration() -> None:
    ...


@tenancy.isolated(scope="self")
@router.patch("/scoped")
async def attribute_declaration() -> None:
    ...
''',
    )
    _write(
        root,
        "src/routes/beta.py",
        '''"""Beta routes - included without router-level auth."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/beta")


@router.get("/open")
def open_endpoint() -> None:
    ...
''',
    )
    _write(
        root,
        "src/routes/gamma.py",
        '''"""Gamma routes - never included anywhere."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/gamma")


@router.delete("/{item_id}")
def delete_item(item_id: str) -> None:
    ...
''',
    )
    _write(
        root,
        "src/routes/dead.py",
        '''"""A second router that is never included."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/dead")


@router.head("/dead")
def dead_endpoint() -> None:
    ...
''',
    )
    _write(
        root,
        "src/routes/composite.py",
        '''"""A composite router, as src/routes/transactions.py builds it."""

from fastapi import APIRouter

child = APIRouter(prefix="/api/v1/child")


@child.get("/leaf")
def leaf() -> None:
    ...


router = APIRouter()
router.include_router(child)
''',
    )
    _write(
        root,
        "src/middleware/edge.py",
        '''"""A route declared in a middleware-shaped directory must still be found."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/edge")


@router.get("/ping")
def ping() -> None:
    ...
''',
    )
    _write(
        root,
        "src/middleware/not_routes.py",
        '''"""Helpers with documentation examples.

    Usage::

        @router.get("/documentation-only")
        async def example():
            ...
"""


def helper() -> None:
    ...
''',
    )
    _write(
        root,
        "src/routes/broken.py",
        "def not_python(:\n",
    )
    _write(
        root,
        "src/models/thing.py",
        '''"""Synthetic models."""

from sqlalchemy import Column
from sqlalchemy.orm import mapped_column

from src.config.database import Base
from src.tenancy.scope_enforcement import EntityScoped


class WithEntity(Base):
    __tablename__ = "with_entity"

    entity_id = mapped_column(nullable=True)


class StrictEntity(Base):
    __tablename__ = "strict_entity"

    entity_id = mapped_column(nullable=False)


class NoNullable(Base):
    __tablename__ = "no_nullable"

    entity_id = mapped_column()


class WithoutEntity(Base):
    __tablename__ = "without_entity"

    name = mapped_column()


class LegacyColumnEntity(Base):
    __tablename__ = "legacy_column"

    entity_id = Column(nullable=True)


class InheritsEntityScope(EntityScoped, Base):
    __tablename__ = "inherits_entity_scope"

    name = mapped_column()


class NotAModel:
    __tablename__ = "not_a_model"

    entity_id = mapped_column()
''',
    )
    _write(
        root,
        "src/index.py",
        '''"""Synthetic app entry point."""

from fastapi import Depends, FastAPI

from src.middleware.edge import router as edge_router
from src.routes.alpha import router as alpha_router
from src.routes.beta import router as beta_router
from src.routes.composite import router as composite_router

app = FastAPI()
_AUTH = [Depends(lambda: None)]
app.include_router(alpha_router, dependencies=_AUTH)
app.include_router(beta_router)
app.include_router(composite_router)
app.include_router(edge_router, dependencies=_AUTH)
''',
    )


def _route(inventory: Inventory, module: str, function: str) -> RouteInfo:
    matches = [route for route in inventory.routes
               if route.module == module and route.function == function]
    assert len(matches) == 1, f"expected one route {module}:{function}, got {matches}"
    return matches[0]


def _router(inventory: Inventory, module: str, var: str) -> RouterInfo:
    matches = [router for router in inventory.routers
               if router.module == module and router.var == var]
    assert len(matches) == 1, f"expected one router {module}:{var}, got {matches}"
    return matches[0]


def _model(inventory: Inventory, class_name: str) -> ModelInfo:
    matches = [model for model in inventory.models if model.class_name == class_name]
    assert len(matches) == 1, f"expected one model {class_name}, got {matches}"
    return matches[0]


def _contains_path(value: object) -> bool:
    if isinstance(value, Path):
        return True
    if isinstance(value, dict):
        return any(_contains_path(key) or _contains_path(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_path(item) for item in value)
    return False


_DECORATOR_RE = re.compile(
    r"@\s*[A-Za-z_]\w*\s*\.\s*"
    r"(?:websocket_route|websocket|get|post|put|patch|delete|head|options)\s*\("
)
_STRIPPED_TOKEN_TYPES = frozenset(
    {
        tokenize.COMMENT,
        tokenize.STRING,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
    }
)


def _naive_route_decorator_count(api_dir: Path) -> int:
    """Count ``@<var>.<method>(`` occurrences from tokens, so docstrings do not count.

    A raw regex over the source finds 147 ``@router.`` hits; three of those are documentation
    examples inside middleware docstrings.  Stripping string and comment tokens makes the
    textual count describe code, and it then checks the AST scanner independently.
    """
    total = 0
    for path in sorted((api_dir / "src").rglob("*.py")):
        tokens: list[str] = []
        with path.open("r", encoding="utf-8") as handle:
            for token in tokenize.generate_tokens(handle.readline):
                if token.type in _STRIPPED_TOKEN_TYPES:
                    continue
                tokens.append(token.string)
        total += len(_DECORATOR_RE.findall(" ".join(tokens)))
    return total


def _index_includes(api_dir: Path) -> dict[str, tuple[tuple[str, str], bool]]:
    """Map each ``src/index.py`` include alias to ``((module, original_name), has_deps)``."""
    tree = ast.parse((api_dir / "src" / "index.py").read_text(encoding="utf-8"))
    aliases: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("src."):
            module = node.module.replace(".", "/") + ".py"
            for alias in node.names:
                aliases[alias.asname or alias.name] = (module, alias.name)
    includes: dict[str, tuple[tuple[str, str], bool]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "include_router":
            continue
        if not isinstance(func.value, ast.Name) or func.value.id != "app":
            continue
        if not node.args or not isinstance(node.args[0], ast.Name):
            continue
        target = aliases.get(node.args[0].id)
        if target is None:
            continue
        has_dependencies = any(keyword.arg == "dependencies" for keyword in node.keywords)
        includes[node.args[0].id] = (target, has_dependencies)
    return includes


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def synthetic_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("synthetic-api")
    _build_synthetic_tree(root)
    return root


@pytest.fixture(scope="module")
def synthetic(synthetic_root: Path) -> Inventory:
    return scan(synthetic_root)


@pytest.fixture(scope="module")
def real() -> Inventory:
    return scan(API_DIR)


# ---------------------------------------------------------------------------
# Synthetic-tree tests: routes and declarations
# ---------------------------------------------------------------------------


def test_declared_route_records_scope_and_auth(synthetic: Inventory) -> None:
    route = _route(synthetic, "src/routes/alpha.py", "list_items")
    assert route.method == "GET"
    assert route.path == "/api/v1/alpha/items"
    assert route.has_isolation_decl is True
    assert route.declared_scope == "entity:required"
    assert route.auth_required is True
    assert route.router_var == "router"
    assert route.line > 0


def test_undeclared_route_is_reported_as_a_gap(synthetic: Inventory) -> None:
    route = _route(synthetic, "src/routes/alpha.py", "create_item")
    assert route.method == "POST"
    assert route.has_isolation_decl is False
    assert route.declared_scope is None


def test_bare_isolated_decorator_declares_without_scope(synthetic: Inventory) -> None:
    route = _route(synthetic, "src/routes/alpha.py", "bare_declaration")
    assert route.has_isolation_decl is True
    assert route.declared_scope is None


def test_attribute_isolated_decorator_reads_scope(synthetic: Inventory) -> None:
    route = _route(synthetic, "src/routes/alpha.py", "attribute_declaration")
    assert route.has_isolation_decl is True
    assert route.declared_scope == "self"


def test_empty_decorator_path_keeps_only_the_prefix(synthetic: Inventory) -> None:
    route = _route(synthetic, "src/routes/alpha.py", "alpha_root")
    assert route.path == "/api/v1/alpha"


def test_route_in_middleware_shaped_module_is_found(synthetic: Inventory) -> None:
    route = _route(synthetic, "src/middleware/edge.py", "ping")
    assert route.path == "/api/v1/edge/ping"
    assert route.auth_required is True


def test_docstring_decorator_is_not_a_route(synthetic: Inventory) -> None:
    assert not [route for route in synthetic.routes
                if route.module == "src/middleware/not_routes.py"]


# ---------------------------------------------------------------------------
# Synthetic-tree tests: router inclusion and auth
# ---------------------------------------------------------------------------


def test_router_included_with_auth_is_authenticated(synthetic: Inventory) -> None:
    router = _router(synthetic, "src/routes/alpha.py", "router")
    assert router.prefix == "/api/v1/alpha"
    assert router.included is True
    assert router.auth_required is True


def test_router_included_without_auth_is_public(synthetic: Inventory) -> None:
    router = _router(synthetic, "src/routes/beta.py", "router")
    assert router.included is True
    assert router.auth_required is False
    assert _route(synthetic, "src/routes/beta.py", "open_endpoint").auth_required is False


def test_router_never_included_is_dead(synthetic: Inventory) -> None:
    for module in ("src/routes/gamma.py", "src/routes/dead.py"):
        router = _router(synthetic, module, "router")
        assert router.included is False
        assert router.auth_required is None
    assert _route(synthetic, "src/routes/gamma.py", "delete_item").auth_required is None


def test_composite_router_child_is_included_transitively(synthetic: Inventory) -> None:
    child = _router(synthetic, "src/routes/composite.py", "child")
    assert child.included is True
    assert child.auth_required is False
    leaf = _route(synthetic, "src/routes/composite.py", "leaf")
    assert leaf.path == "/api/v1/child/leaf"
    assert leaf.auth_required is False


def test_routers_are_sorted_by_module_and_var(synthetic: Inventory) -> None:
    keys = [(router.module, router.var) for router in synthetic.routers]
    assert keys == sorted(keys)


def test_routes_are_sorted_by_module_and_line(synthetic: Inventory) -> None:
    keys = [(route.module, route.line) for route in synthetic.routes]
    assert keys == sorted(keys)


def test_unparsable_module_is_skipped(synthetic: Inventory) -> None:
    assert not [route for route in synthetic.routes if route.module == "src/routes/broken.py"]


# ---------------------------------------------------------------------------
# Synthetic-tree tests: incomplete scans are never read as clean
# ---------------------------------------------------------------------------


def test_unparsable_file_forces_incomplete_scan(synthetic: Inventory) -> None:
    text = summarise(synthetic)
    assert "scan: INCOMPLETE" in text
    assert "ERRORS" in text
    assert "src/routes/broken.py" in text
    assert [error for error in synthetic.errors
            if error.path == "src/routes/broken.py"]
    # The parsable files are still inventoried: a drop is reported, not hidden.
    assert _route(synthetic, "src/routes/alpha.py", "list_items")


def test_missing_src_forces_incomplete_scan(tmp_path: Path) -> None:
    inventory = scan(tmp_path / "nowhere")
    assert [error for error in inventory.errors if error.path == "src"]
    assert "scan: INCOMPLETE" in summarise(inventory)


def test_missing_app_include_module_is_reported(tmp_path: Path) -> None:
    _write(tmp_path, "src/__init__.py", "")
    inventory = scan(tmp_path)
    assert [error for error in inventory.errors if error.path == "src/index.py"]
    assert "INCOMPLETE" in summarise(inventory)


def test_as_json_exposes_scan_errors(synthetic: Inventory) -> None:
    payload = as_json(synthetic)
    assert payload["scan"] == "INCOMPLETE"
    assert [error["path"] for error in payload["errors"]] == ["src/routes/broken.py"]
    assert payload["counts"]["errors"] == 1


# ---------------------------------------------------------------------------
# Synthetic-tree tests: models
# ---------------------------------------------------------------------------


def test_model_with_entity_id(synthetic: Inventory) -> None:
    model = _model(synthetic, "WithEntity")
    assert model.module == "src/models/thing.py"
    assert model.table == "with_entity"
    assert model.has_entity_id is True
    assert model.entity_id_nullable is True


def test_model_nullable_false_is_read(synthetic: Inventory) -> None:
    model = _model(synthetic, "StrictEntity")
    assert model.has_entity_id is True
    assert model.entity_id_nullable is False


def test_model_without_nullable_keyword_is_unknown(synthetic: Inventory) -> None:
    model = _model(synthetic, "NoNullable")
    assert model.has_entity_id is True
    assert model.entity_id_nullable is None


def test_model_without_entity_id(synthetic: Inventory) -> None:
    model = _model(synthetic, "WithoutEntity")
    assert model.table == "without_entity"
    assert model.has_entity_id is False
    assert model.entity_id_nullable is None


def test_column_style_entity_id_is_detected(synthetic: Inventory) -> None:
    model = _model(synthetic, "LegacyColumnEntity")
    assert model.has_entity_id is True
    assert model.entity_id_nullable is True


def test_inherited_entity_scoped_mixin_is_detected(synthetic: Inventory) -> None:
    """A class gets entity_id from the base list, not only from its own body."""
    model = _model(synthetic, "InheritsEntityScope")
    assert model.module == "src/models/thing.py"
    assert model.has_entity_id is True
    # No literal ``nullable=`` exists in the class body, so nullability is unknown.
    assert model.entity_id_nullable is None


def test_non_base_class_is_ignored(synthetic: Inventory) -> None:
    assert not [model for model in synthetic.models if model.class_name == "NotAModel"]


# ---------------------------------------------------------------------------
# Synthetic-tree tests: report and JSON
# ---------------------------------------------------------------------------


def test_summarise_is_deterministic_and_has_gaps(synthetic: Inventory,
                                                 synthetic_root: Path) -> None:
    first = summarise(synthetic)
    assert first == summarise(scan(synthetic_root))
    assert "GAPS" in first
    assert "list_items" in first


def test_as_json_is_plain_and_serialisable(synthetic: Inventory) -> None:
    payload = as_json(synthetic)
    encoded = json.dumps(payload, sort_keys=True)
    assert json.loads(encoded) == payload
    assert not _contains_path(payload)
    assert payload["counts"]["routes"] == len(synthetic.routes)
    assert payload["counts"]["models"] == len(synthetic.models)


def test_summarise_labels_router_dependencies_not_auth(synthetic: Inventory) -> None:
    text = summarise(synthetic)
    assert "router-level deps" in text
    routers_section = text.split("ROUTERS (")[1].split("ROUTES (")[0]
    assert "auth required" not in routers_section
    assert "auth required" not in text
    assert "[no-deps]" in routers_section


def test_missing_src_returns_empty_inventory(tmp_path: Path) -> None:
    inventory = scan(tmp_path / "nowhere")
    assert inventory.routes == ()
    assert inventory.models == ()
    assert inventory.routers == ()
    assert inventory.errors
    assert "routes: 0" in summarise(inventory)


def test_cli_json_output(synthetic_root: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(API_DIR / "scripts" / "isolation_audit.py"),
         "--root", str(synthetic_root), "--json"],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["counts"]["routes"] == len(scan(synthetic_root).routes)


def test_cli_text_output(synthetic_root: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(API_DIR / "scripts" / "isolation_audit.py"),
         "--root", str(synthetic_root)],
        cwd=API_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0
    assert "GAPS" in result.stdout
    assert "scan: INCOMPLETE" in result.stdout
    assert "src/routes/broken.py" in result.stderr


# ---------------------------------------------------------------------------
# Real-tree tests (contract success criteria 1-6)
# ---------------------------------------------------------------------------


def test_real_route_count_matches_naive_decorator_count(real: Inventory) -> None:
    assert len(real.routes) == _naive_route_decorator_count(API_DIR)
    assert len(real.routes) > 0


def test_real_every_route_reports_its_module(real: Inventory) -> None:
    assert real.routes
    for route in real.routes:
        assert route.module.startswith("src/")
        assert route.module.endswith(".py")
        assert route.method in {
            "GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "WS"
        }


def test_real_tree_scan_is_clean(real: Inventory) -> None:
    assert real.errors == ()
    assert "scan: CLEAN" in summarise(real)


def test_real_tree_has_exactly_one_websocket_route(real: Inventory) -> None:
    ws_routes = [route for route in real.routes if route.method == "WS"]
    assert len(ws_routes) == 1
    assert ws_routes[0].path.endswith("/ws/chat/{session_id}")


def test_real_transactions_module_is_represented(real: Inventory) -> None:
    assert [route for route in real.routes if route.module == "src/routes/transactions.py"]


def test_real_public_routers_have_no_auth(real: Inventory) -> None:
    includes = _index_includes(API_DIR)
    for alias in (
        "bug_reports_router",
        "chat_ws_router",
        "entities_public_router",
        "sandbox_router",
    ):
        target, has_dependencies = includes[alias]
        assert has_dependencies is False
        router = [item for item in real.routers
                  if (item.module, item.var) == target]
        assert len(router) == 1, f"{alias} resolved to {target} with {len(router)} matches"
        assert router[0].auth_required is False, alias


@pytest.mark.parametrize("alias", ["approvals_router", "transactions_router", "vat_router"])
def test_real_authenticated_routers(real: Inventory, alias: str) -> None:
    includes = _index_includes(API_DIR)
    target, has_dependencies = includes[alias]
    assert has_dependencies is True
    router = [item for item in real.routers if (item.module, item.var) == target]
    assert len(router) == 1
    assert router[0].auth_required is True


def test_real_transaction_model_has_entity_id(real: Inventory) -> None:
    models = [model for model in real.models
              if model.module == "src/models/transaction.py" and model.class_name == "Transaction"]
    assert len(models) == 1
    assert models[0].table == "transactions"
    assert models[0].has_entity_id is True
    assert models[0].entity_id_nullable is True


def test_real_vat_models_inherit_entity_id(real: Inventory) -> None:
    """T3 put these three on the ``EntityScoped`` mixin; the scanner follows the base.

    This test replaces ``test_real_vat_models_have_no_entity_id``, which asserted the
    opposite.  That test kept passing after T3 because the scanner only looked inside class
    bodies -- a green test describing code that no longer existed.
    """
    vat_models = [model for model in real.models if model.module == "src/models/vat.py"]
    assert {model.class_name for model in vat_models} == {"VatPeriod", "VatReturn",
                                                          "VatAdjustment"}
    assert all(model.has_entity_id is True for model in vat_models)
    assert all(model.entity_id_nullable is None for model in vat_models)


def test_real_approval_settings_has_no_entity_id(real: Inventory) -> None:
    """``approval_settings`` stays tenant-level by the T2 taxonomy: no mixin, no column."""
    models = [model for model in real.models if model.class_name == "ApprovalSettings"]
    assert len(models) == 1
    assert models[0].has_entity_id is False
    assert models[0].entity_id_nullable is None


def test_real_t3b_models_have_entity_id(real: Inventory) -> None:
    """The six T3b tables report the column, including through the inherited mixin."""
    by_table = {model.table: model for model in real.models}
    assert all(
        by_table[table].has_entity_id is True
        for table in (
            "bank_transactions",
            "credit_notes",
            "invoice_lines",
            "ledger_outbox",
            "postings",
            "vat_lines",
        )
    )


def test_real_tree_entity_id_totals_and_remaining_unscoped_set(real: Inventory) -> None:
    """35 models carry ``entity_id``; exactly ten legitimately do not.

    Point 6's ``inventory_items`` and ``stock_movements`` joined the scoped
    set: stock belongs to one company, and a cross-entity read must be
    filtered like every other ledger table.

    ``credit_note_lines`` (point 7) is unscoped by design: it belongs to a
    credit note, which is already scoped, and has no life of its own to
    scope — exactly as ``invoice_lines`` was before T3b.

    ``integration_credential_audit`` (credential vault) is unscoped by design: it is
    the audit trail of a credential, and ``integration_credentials`` is the 35th
    scoped model. The audit row has no life of its own to scope.

    ``user_invites`` (T5b) joins the unscoped set by design: an invitation is
    tenant-wide, not for one company, because ``T-D1`` is database-per-customer.
    ``tenants`` (T6b) is the strongest case of all: it is the control-plane
    registry that maps a customer to a database, so it cannot belong to one
    company inside a database it exists to find.
    """
    with_column = [model for model in real.models if model.has_entity_id]
    without = [model for model in real.models if not model.has_entity_id]
    assert len(with_column) == 35
    assert sorted(model.table for model in without) == [
        "approval_settings",
        "bug_reports",
        "credit_note_lines",
        "entities",
        "integration_credential_audit",
        "sandbox_redemptions",
        "tax_jurisdictions",
        "tenants",
        "user_invites",
        "users",
    ]


def test_real_summarise_is_deterministic(real: Inventory) -> None:
    assert summarise(real) == summarise(scan(API_DIR))


def test_real_routes_are_sorted(real: Inventory) -> None:
    keys = [(route.module, route.line) for route in real.routes]
    assert keys == sorted(keys)


def test_real_as_json_round_trips(real: Inventory) -> None:
    payload = as_json(real)
    encoded = json.dumps(payload, indent=2, sort_keys=True)
    assert json.loads(encoded) == payload
    assert not _contains_path(payload)
    assert payload["counts"]["routes"] == len(real.routes)
    assert payload["counts"]["models"] == len(real.models)
    assert payload["counts"]["routers"] == len(real.routers)
