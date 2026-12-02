"""Read-only, AST-based inventory of the API's tenancy isolation posture.

WHY AST AND NOT RUNTIME
-----------------------
Importing ``src/index.py`` builds the FastAPI application at import time: it constructs a
database engine, reads settings and pulls in every router.  A tenancy audit must run in any
environment -- before migrations, without credentials, on a checkout -- so this module parses
source with the standard library's ``ast`` and never imports the application.  It sees the
decorator the developer actually wrote and it cannot be fooled by a router that was never
included.  T2's runtime check compares this result against ``app.routes``; the two must agree.

HONEST LIMIT
------------
This reports; it does not enforce.  Nothing here can fail a build, annotate a route or change
runtime behaviour.  It is the worklist the enforcement slices are built from.  A clean report
is not a proof of isolation, and a gap in the report is a question, not a verdict.  What it
*does* guarantee is honesty about its own coverage: every file it could not read or parse, and
every path it expected but did not find, is listed in ``Inventory.errors`` and forces the
report header to ``scan: INCOMPLETE``.

INTERPRETIVE NOTES
------------------
* Every ``.py`` file under ``src/`` is scanned, including ``src/middleware/``: a route is a
  route wherever it is declared, and a directory allowlist would be exactly the kind of
  hand-maintained exclusion the tenancy programme exists to abolish.
* ``@router.get(...)`` examples inside docstrings are documentation, not routes.  The AST
  cannot see them and neither does this scanner; a regex over raw source will, which is why
  the self-consistency test strips string and comment tokens before counting.
* ``RouterInfo.var`` is the module-level variable name.  ``src/index.py`` often imports it
  under another alias (``from src.routes.bug_reports import router as bug_reports_router``);
  inclusion is resolved through those aliases, but the inventory reports the name the module
  itself uses.  A router reachable only through another router's ``include_router`` (the
  composite in ``src/routes/transactions.py``) counts as included and inherits the
  authentication of the path that reaches it.
* ``entity_id`` is detected in **two** declaration styles, because T3 made the second one
  real: an assignment in the class body (``mapped_column``/``Column``) or inheritance from a
  base literally named ``EntityScoped``, T3's declarative mixin.  The base is read from the
  AST's base list; the model is never imported.  This matters: 15 models became entity-scoped
  without a single ``entity_id`` line of their own, and a body-only scan would keep reporting
  them as unscoped -- a report that contradicts the code is worse than no report.
* ``entity_id_nullable`` is read only from an explicit literal ``nullable=`` keyword.  When
  the keyword is absent the value is ``None``: SQLAlchemy would infer nullability from the
  annotation, but this scanner deliberately does not guess, because a wrong inferred answer
  is worse than an admitted unknown.  An inherited ``entity_id`` therefore reports ``None``:
  the class body carries no literal, and reading the mixin's source to fill it in would add
  a second, unaudited source of truth.
* ``auth_required`` on a route or router means "the include path carries router-level
  ``dependencies``", NOT "the endpoint authenticates": ``bug_reports_router`` and
  ``chat_ws_router`` authenticate inside the route and are reported ``False``.
* The ``isolated(...)`` keywords are read only as literal strings; an absent keyword is
  ``None``, never the decorator's default.  ``perm_module`` is the permission-matrix name and
  ``module`` remains the source file, so the two cannot be confused.
* ``websocket`` / ``websocket_route`` decorators are inventoried as routes with
  ``method == "WS"``, so a runtime cross-check against ``app.routes`` sees them.
* ``decl_order_ok`` is judged from the AST, whose decorator list is source order (top to
  bottom): ``isolated`` must come after every route/websocket decorator and immediately
  above the ``def``.  A declaration placed above ``@router.get`` lands on an object FastAPI
  never registers, so an out-of-order route is reported as broken even though its keywords
  parse.
"""

from __future__ import annotations

import ast
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

HTTP_METHODS: tuple[str, ...] = ("get", "post", "put", "patch", "delete", "head", "options")
_HTTP_METHODS = frozenset(HTTP_METHODS)
_WS_METHODS = frozenset({"websocket", "websocket_route"})
_ISOLATION_DECORATOR = "isolated"
_ENTITY_ID = "entity_id"
_ENTITY_SCOPED_MIXIN = "EntityScoped"
_APP_INCLUDE_MODULE = "src/index.py"


@dataclass(frozen=True)
class ScanError:
    """A path the scanner expected but could not read, parse or find.

    ``path`` is relative to the scan root (``src`` itself for a missing ``src/``).
    """

    path: str
    message: str


@dataclass(frozen=True)
class RouteInfo:
    """One decorated route function.

    ``line`` is the line of the route decorator, not of the ``def``; ``path`` is the router
    prefix joined to the decorator's literal path.  ``auth_required`` is about router-level
    ``dependencies`` only: ``False`` means "no router-level dependencies", NOT
    "unauthenticated" -- ``bug_reports_router`` and ``chat_ws_router`` authenticate inside the
    route and are still reported ``False``.

    ``module`` is the source file that declares the route.  The permission-matrix name the
    ``isolated`` decorator records is ``perm_module`` -- a separate field because the two
    names have nothing to do with each other.  ``declared_scope`` (aliased read-only as
    ``scope``) is the decorator's ``scope`` keyword; ``auth`` and ``access`` are its other
    two.  All four declaration fields are ``None`` when the route is undeclared or the
    decorator omits the keyword: this scanner reports what is written, never a default.

    ``decl_order_ok`` is the decorator-order verdict.  ``isolated`` must sit *below* every
    route decorator (the one whose call FastAPI registers) and immediately above the ``def``:
    anywhere else the metadata lands on a function FastAPI never sees.  ``None`` when the
    function carries no ``isolated`` decorator.
    """

    module: str
    function: str
    method: str
    path: str
    line: int
    router_var: str
    auth_required: bool | None
    has_isolation_decl: bool
    declared_scope: str | None
    auth: str | None = None
    perm_module: str | None = None
    access: str | None = None
    decl_order_ok: bool | None = None

    @property
    def scope(self) -> str | None:
        """The ``isolated`` decorator's ``scope`` keyword (alias of ``declared_scope``)."""
        return self.declared_scope


@dataclass(frozen=True)
class ModelInfo:
    """One SQLAlchemy ``Base`` subclass under ``src/models/``.

    ``has_entity_id`` is ``True`` when the class body declares the column or the class
    inherits ``EntityScoped``.  ``entity_id_nullable`` is ``None`` for an inherited column:
    no literal is declared in the class body, so the scanner reports unknown rather than
    importing the mixin to guess.
    """

    module: str
    class_name: str
    table: str
    has_entity_id: bool
    entity_id_nullable: bool | None


@dataclass(frozen=True)
class RouterInfo:
    """One module-level ``APIRouter(...)`` assignment.

    ``auth_required`` is about router-level ``dependencies`` only: ``False`` means "no
    router-level dependencies", NOT "unauthenticated" -- ``bug_reports_router`` and
    ``chat_ws_router`` authenticate inside the route and are still reported ``False``.
    """

    var: str
    module: str
    prefix: str
    included: bool
    auth_required: bool | None


@dataclass(frozen=True)
class Inventory:
    """The whole-tree audit result.

    ``errors`` lists every file that could not be read or parsed plus every expected-but-missing
    path; a non-empty tuple means the report is incomplete and must not be read as clean.
    """

    routes: tuple[RouteInfo, ...]
    models: tuple[ModelInfo, ...]
    routers: tuple[RouterInfo, ...]
    errors: tuple[ScanError, ...] = ()


# ---------------------------------------------------------------------------
# AST helpers
# ---------------------------------------------------------------------------


def _modules(app_dir: Path) -> tuple[list[tuple[str, ast.Module]], list[ScanError]]:
    """Return ``(module_path, tree)`` for every parsable ``.py`` file under ``src/``.

    Every file that cannot be read or parsed is returned as a :class:`ScanError` rather than
    silently dropped: this inventory is the worklist for a launch gate, so a missing entry is
    worse than a crash.
    """
    src = app_dir / "src"
    errors: list[ScanError] = []
    if not src.is_dir():
        return [], [ScanError(path="src", message="missing: expected a src/ directory")]
    modules: list[tuple[str, ast.Module]] = []
    for path in sorted(src.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        module = path.relative_to(app_dir).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError) as error:
            errors.append(ScanError(path=module, message=f"{type(error).__name__}: {error}"))
            continue
        modules.append((module, tree))
    return modules, errors


def _string_keyword(call: ast.Call, name: str) -> str | None:
    """Return the literal string value of keyword ``name`` on ``call``, if any."""
    for keyword in call.keywords:
        if keyword.arg != name:
            continue
        value = keyword.value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
    return None


def _is_api_router_call(node: ast.expr | None) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id == "APIRouter"
    return isinstance(func, ast.Attribute) and func.attr == "APIRouter"


def _assigned_name(node: ast.stmt) -> tuple[str, ast.expr, int] | None:
    """Return ``(name, value, line)`` for a simple ``name = value`` statement."""
    if isinstance(node, ast.Assign):
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            return None
        return node.targets[0].id, node.value, node.lineno
    if isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target,
                                                                                ast.Name):
        return node.target.id, node.value, node.lineno
    return None


def _route_decorator(decorator: ast.expr) -> tuple[str, str, str] | None:
    """Return ``(METHOD, path, router_var)`` for an ``@x.<method>(...)`` decorator.

    ``websocket`` / ``websocket_route`` decorators yield the literal method ``"WS"``.
    """
    if not isinstance(decorator, ast.Call):
        return None
    func = decorator.func
    if not isinstance(func, ast.Attribute):
        return None
    if func.attr in _WS_METHODS:
        method = "WS"
    elif func.attr in _HTTP_METHODS:
        method = func.attr.upper()
    else:
        return None
    path = ""
    if decorator.args:
        first = decorator.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            path = first.value
    return method, path, ast.unparse(func.value)


def _is_isolation_decorator(decorator: ast.expr) -> bool:
    """Return whether ``decorator`` names the ``isolated`` decorator."""
    target: ast.expr = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(target, ast.Name):
        name = target.id
    elif isinstance(target, ast.Attribute):
        name = target.attr
    else:
        return False
    return name == _ISOLATION_DECORATOR


def _declaration_order_ok(decorators: Sequence[ast.expr]) -> bool | None:
    """Return whether ``isolated`` is below every route decorator and next to the ``def``.

    ``decorator_list`` is in source order, top to bottom, and the ``def`` sits directly below
    the last entry, so "adjacent to the def" means the ``isolated`` decorator is last.
    ``None`` when there is no ``isolated`` decorator to judge.
    """
    isolated_index: int | None = None
    route_indexes: list[int] = []
    for index, decorator in enumerate(decorators):
        if _is_isolation_decorator(decorator):
            if isolated_index is None:
                isolated_index = index
        elif _route_decorator(decorator) is not None:
            route_indexes.append(index)
    if isolated_index is None:
        return None
    return isolated_index == len(decorators) - 1 and all(
        isolated_index > route_index for route_index in route_indexes
    )


def _isolation_declaration(
    decorators: Sequence[ast.expr],
) -> tuple[bool, str | None, str | None, str | None, str | None]:
    """Return ``(declared, scope, auth, perm_module, access)`` for an ``isolated`` decorator.

    Only literal keyword values are read; an absent keyword is reported ``None`` rather than
    guessed from the decorator's signature default.  The first ``isolated`` decorator wins,
    matching the single-declaration-per-route rule the manifest enforces.
    """
    for decorator in decorators:
        if not _is_isolation_decorator(decorator):
            continue
        if not isinstance(decorator, ast.Call):
            return True, None, None, None, None
        return (
            True,
            _string_keyword(decorator, "scope"),
            _string_keyword(decorator, "auth"),
            _string_keyword(decorator, "module"),
            _string_keyword(decorator, "access"),
        )
    return False, None, None, None, None


def _has_base(node: ast.ClassDef) -> bool:
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == "Base":
            return True
        if isinstance(base, ast.Attribute) and base.attr == "Base":
            return True
    return False


def _table_name(node: ast.ClassDef) -> str:
    for stmt in node.body:
        assigned = _assigned_name(stmt)
        if assigned is None or assigned[0] != "__tablename__":
            continue
        value = assigned[1]
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return value.value
    return ""


def _entity_column(node: ast.ClassDef) -> tuple[bool, bool | None]:
    """Return ``(has_entity_id, nullable)`` for a column declared in the class body.

    ``nullable`` is ``None`` when the keyword is not a literal bool.
    """
    for stmt in node.body:
        assigned = _assigned_name(stmt)
        if assigned is None or assigned[0] != _ENTITY_ID:
            continue
        value = assigned[1]
        if not isinstance(value, ast.Call):
            continue
        func = value.func
        func_name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if func_name not in ("mapped_column", "Column"):
            continue
        nullable: bool | None = None
        for keyword in value.keywords:
            if keyword.arg != "nullable":
                continue
            argument = keyword.value
            if isinstance(argument, ast.Constant) and isinstance(argument.value, bool):
                nullable = argument.value
        return True, nullable
    return False, None


def _inherits_entity_scope(node: ast.ClassDef) -> bool:
    """Return whether ``node`` inherits the ``EntityScoped`` mixin.

    Only the base's *name* is read, from the AST: importing the model to ask
    ``issubclass`` would drag in the database engine and defeat the point of a
    scan that runs on a bare checkout.  A base spelled ``EntityScoped`` or
    ``something.EntityScoped`` counts; an aliased import
    (``... import EntityScoped as ES``) is not resolved, which can only make the
    report pessimistic -- a class it fails to recognise is listed as a gap for a
    human to look at, never silently cleared.
    """
    for base in node.bases:
        if isinstance(base, ast.Name) and base.id == _ENTITY_SCOPED_MIXIN:
            return True
        if isinstance(base, ast.Attribute) and base.attr == _ENTITY_SCOPED_MIXIN:
            return True
    return False


def _import_aliases(tree: ast.Module) -> dict[str, tuple[str, str]]:
    """Map ``alias -> (module_path, original_name)`` for ``from src... import ...``."""
    aliases: dict[str, tuple[str, str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        if not node.module.startswith("src."):
            continue
        module = node.module.replace(".", "/") + ".py"
        for alias in node.names:
            aliases[alias.asname or alias.name] = (module, alias.name)
    return aliases


def _join(prefix: str, path: str) -> str:
    """Concatenate a router prefix and a decorator path, collapsing one join slash."""
    if prefix.endswith("/") and path.startswith("/"):
        return prefix[:-1] + path
    return prefix + path


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _RouterDecl:
    module: str
    var: str
    prefix: str
    line: int


@dataclass(frozen=True)
class _Include:
    module: str
    var: str
    has_dependencies: bool


def _router_declarations(module: str, tree: ast.Module) -> list[_RouterDecl]:
    """Collect module-level ``<var> = APIRouter(...)`` assignments."""
    declarations: list[_RouterDecl] = []
    seen: set[str] = set()
    for node in tree.body:
        assigned = _assigned_name(node)
        if assigned is None or not _is_api_router_call(assigned[1]):
            continue
        name, value, line = assigned
        if name in seen:
            continue
        seen.add(name)
        assert isinstance(value, ast.Call)
        declarations.append(_RouterDecl(module, name, _string_keyword(value, "prefix") or "", line))
    declarations.sort(key=lambda declaration: declaration.line)
    return declarations


def _router_includes(
    module: str, tree: ast.Module, router_vars: set[str]
) -> list[tuple[str, str, bool]]:
    """Collect ``<parent>.include_router(<child>, ...)`` edges inside one module."""
    edges: list[tuple[str, str, bool]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "include_router":
            continue
        if not isinstance(func.value, ast.Name) or func.value.id not in router_vars:
            continue
        if not node.args or not isinstance(node.args[0], ast.Name):
            continue
        child = node.args[0].id
        if child not in router_vars:
            continue
        has_dependencies = any(keyword.arg == "dependencies" for keyword in node.keywords)
        edges.append((func.value.id, child, has_dependencies))
    return edges


def _app_includes(tree: ast.Module) -> list[_Include]:
    """Collect ``app.include_router(<alias>, ...)`` calls from ``src/index.py``."""
    aliases = _import_aliases(tree)
    includes: list[_Include] = []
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
        includes.append(_Include(target[0], target[1], has_dependencies))
    return includes


def _reachable_routers(
    app_includes: Sequence[_Include],
    edges: dict[tuple[str, str], list[tuple[tuple[str, str], bool]]],
) -> dict[tuple[str, str], bool]:
    """Return ``key -> auth_required`` for every router reachable from ``app``.

    Conservative: if any path reaches a router through an include call with a ``dependencies``
    keyword, that router is reported as carrying router-level dependencies (``auth_required``
    is ``True``).  That is a statement about the include path, not about the endpoint's own
    authentication.
    """
    auth: dict[tuple[str, str], bool] = {}
    queue: deque[tuple[str, str]] = deque()
    for include in app_includes:
        key = (include.module, include.var)
        if key not in auth:
            auth[key] = include.has_dependencies
            queue.append(key)
        elif include.has_dependencies and not auth[key]:
            auth[key] = True
            queue.append(key)
    while queue:
        key = queue.popleft()
        for child, edge_auth in edges.get(key, []):
            child_auth = auth[key] or edge_auth
            if child not in auth:
                auth[child] = child_auth
                queue.append(child)
            elif child_auth and not auth[child]:
                auth[child] = True
                queue.append(child)
    return auth


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def scan(app_dir: Path) -> Inventory:
    """Scan ``app_dir/src`` and return the isolation inventory.

    ``app_dir`` is the API directory (the one containing ``src/``).  Parsing failures and
    missing directories yield a partial inventory with the failures recorded in
    ``Inventory.errors`` rather than an exception: this is an audit report, not a gate.
    """
    app_dir = Path(app_dir)
    modules, errors = _modules(app_dir)
    if not (app_dir / _APP_INCLUDE_MODULE).is_file():
        errors.append(
            ScanError(
                path=_APP_INCLUDE_MODULE,
                message="missing: router inclusion cannot be resolved, so every router "
                "reports included=False",
            )
        )

    declarations: dict[str, list[_RouterDecl]] = {}
    edges: dict[tuple[str, str], list[tuple[tuple[str, str], bool]]] = {}
    app_includes: list[_Include] = []
    raw_routes: list[
        tuple[
            str, str, str, str, int, str, bool, str | None, str | None, str | None,
            str | None, bool | None,
        ]
    ] = []
    models: list[ModelInfo] = []

    for module, tree in modules:
        router_declarations = _router_declarations(module, tree)
        declarations[module] = router_declarations
        router_vars = {declaration.var for declaration in router_declarations}
        if router_vars:
            for parent, child, has_dependencies in _router_includes(module, tree, router_vars):
                key = (module, parent)
                edges.setdefault(key, []).append(((module, child), has_dependencies))
        if module == _APP_INCLUDE_MODULE:
            app_includes.extend(_app_includes(tree))

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            has_isolation, scope, auth, perm_module, access = _isolation_declaration(
                node.decorator_list
            )
            decl_order_ok = _declaration_order_ok(node.decorator_list)
            for decorator in node.decorator_list:
                route = _route_decorator(decorator)
                if route is None:
                    continue
                method, path, router_var = route
                raw_routes.append(
                    (
                        module,
                        node.name,
                        method,
                        path,
                        decorator.lineno,
                        router_var,
                        has_isolation,
                        scope,
                        auth,
                        perm_module,
                        access,
                        decl_order_ok,
                    )
                )

        if module.startswith("src/models/"):
            for node in tree.body:
                if not isinstance(node, ast.ClassDef) or not _has_base(node):
                    continue
                has_entity_id, nullable = _entity_column(node)
                if not has_entity_id and _inherits_entity_scope(node):
                    has_entity_id, nullable = True, None
                models.append(
                    ModelInfo(
                        module=module,
                        class_name=node.name,
                        table=_table_name(node),
                        has_entity_id=has_entity_id,
                        entity_id_nullable=nullable,
                    )
                )

    auth = _reachable_routers(app_includes, edges)
    prefixes = {
        (declaration.module, declaration.var): declaration.prefix
        for declarations_list in declarations.values()
        for declaration in declarations_list
    }

    routers = tuple(
        RouterInfo(
            var=declaration.var,
            module=declaration.module,
            prefix=declaration.prefix,
            included=(declaration.module, declaration.var) in auth,
            auth_required=auth.get((declaration.module, declaration.var)),
        )
        for declaration in sorted(
            (declaration for decls in declarations.values() for declaration in decls),
            key=lambda declaration: (declaration.module, declaration.var),
        )
    )

    routes: list[RouteInfo] = []
    for (
        module,
        function,
        method,
        path,
        line,
        router_var,
        has_isolation,
        decl_scope,
        decl_auth,
        perm_module,
        decl_access,
        decl_order_ok,
    ) in raw_routes:
        key = (module, router_var)
        routes.append(
            RouteInfo(
                module=module,
                function=function,
                method=method,
                path=_join(prefixes.get(key, ""), path),
                line=line,
                router_var=router_var,
                auth_required=auth.get(key),
                has_isolation_decl=has_isolation,
                declared_scope=decl_scope,
                auth=decl_auth,
                perm_module=perm_module,
                access=decl_access,
                decl_order_ok=decl_order_ok,
            )
        )

    sorted_routes = sorted(
        routes,
        key=lambda route: (route.module, route.line, route.method, route.function),
    )
    return Inventory(
        routes=tuple(sorted_routes),
        models=tuple(sorted(models, key=lambda model: (model.module, model.class_name))),
        routers=routers,
        errors=tuple(sorted(errors, key=lambda error: (error.path, error.message))),
    )


def summarise(inv: Inventory) -> str:
    """Render a deterministic, human-readable report.  ASCII only, no timestamps."""
    routes = inv.routes
    models = inv.models
    routers = inv.routers
    declared = sum(1 for route in routes if route.has_isolation_decl)
    dead = [router for router in routers if not router.included]
    with_deps = [router for router in routers if router.auth_required is True]
    without_deps = [router for router in routers if router.auth_required is False]
    with_entity = [model for model in models if model.has_entity_id]
    gap_routes = [route for route in routes if not route.has_isolation_decl]
    gap_models = [model for model in models if not model.has_entity_id]
    scan_line = (
        "scan: CLEAN"
        if not inv.errors
        else f"scan: INCOMPLETE ({len(inv.errors)} errors)"
    )

    lines = [
        "TENANCY ISOLATION INVENTORY - audit mode (reports; does not enforce)",
        scan_line,
        f"routes: {len(routes)}   routers: {len(routers)}   models: {len(models)}",
        f"routes with an isolation declaration: {declared}/{len(routes)}",
        "",
        (
            f"ROUTERS ({len(routers)}): included {len(routers) - len(dead)}, "
            f"never included {len(dead)}, router-level deps: {len(with_deps)} with, "
            f"{len(without_deps)} without"
        ),
    ]
    for router in routers:
        if not router.included:
            tag = "dead   "
        elif router.auth_required:
            tag = "deps   "
        else:
            tag = "no-deps"
        lines.append(f"  [{tag}] {router.module}  {router.var}  prefix={router.prefix or '(none)'}")

    lines.append("")
    lines.append(
        f"ROUTES ({len(routes)}): declared {declared}, "
        f"undeclared {len(routes) - declared}"
    )
    for route in routes:
        if route.auth_required is None:
            auth_tag = "?"
        elif route.auth_required:
            auth_tag = "deps"
        else:
            auth_tag = "no-deps"
        if route.has_isolation_decl:
            isolation_tag = (
                f"iso={route.auth}/{route.declared_scope}/"
                f"{route.perm_module}/{route.access}"
            )
        else:
            isolation_tag = "iso=UNDECLARED"
        lines.append(
            f"  {route.method:<7} {route.path or '(no path)'}  "
            f"{route.module}:{route.line} {route.function} [{auth_tag}] {isolation_tag}"
        )

    lines.append("")
    lines.append(
        f"MODELS ({len(models)}): entity_id present {len(with_entity)}, "
        f"absent {len(models) - len(with_entity)}"
    )
    for model in models:
        nullable = (
            "?" if model.entity_id_nullable is None else str(model.entity_id_nullable).lower()
        )
        lines.append(
            f"  {model.module}  {model.class_name}  table={model.table or '(none)'} "
            f"entity_id={'yes' if model.has_entity_id else 'no'} nullable={nullable}"
        )

    lines.append("")
    lines.append(f"GAPS - routes without an isolation declaration ({len(gap_routes)})")
    for route in gap_routes:
        lines.append(
            f"  {route.method} {route.path}  "
            f"({route.module}:{route.line} {route.function})"
        )

    lines.append("")
    lines.append(f"GAPS - models without entity_id ({len(gap_models)})")
    for model in gap_models:
        lines.append(f"  {model.module}  {model.class_name}  table={model.table or '(none)'}")

    if inv.errors:
        lines.append("")
        lines.append(
            f"ERRORS ({len(inv.errors)}) - unreadable or unparsable files, "
            "and expected paths that are missing"
        )
        for error in inv.errors:
            lines.append(f"  {error.path}  {error.message}")

    return "\n".join(lines)


def as_json(inv: Inventory) -> dict[str, object]:
    """Return the inventory as plain JSON-serialisable data (no Paths, no dataclasses)."""
    routes = [
        {
            "module": route.module,
            "function": route.function,
            "method": route.method,
            "path": route.path,
            "line": route.line,
            "router_var": route.router_var,
            "auth_required": route.auth_required,
            "has_isolation_decl": route.has_isolation_decl,
            "scope": route.declared_scope,
            "declared_scope": route.declared_scope,  # compatibility alias; prefer "scope"
            "auth": route.auth,
            "perm_module": route.perm_module,
            "access": route.access,
            "decl_order_ok": route.decl_order_ok,
        }
        for route in inv.routes
    ]
    models = [
        {
            "module": model.module,
            "class_name": model.class_name,
            "table": model.table,
            "has_entity_id": model.has_entity_id,
            "entity_id_nullable": model.entity_id_nullable,
        }
        for model in inv.models
    ]
    routers = [
        {
            "var": router.var,
            "module": router.module,
            "prefix": router.prefix,
            "included": router.included,
            "auth_required": router.auth_required,
        }
        for router in inv.routers
    ]
    return {
        "scan": "CLEAN" if not inv.errors else "INCOMPLETE",
        "errors": [{"path": error.path, "message": error.message} for error in inv.errors],
        "counts": {
            "routes": len(inv.routes),
            "routers": len(inv.routers),
            "errors": len(inv.errors),
            "routers_included": sum(1 for router in inv.routers if router.included),
            "routers_with_auth": sum(
                1 for router in inv.routers if router.auth_required is True
            ),
            "models": len(inv.models),
            "models_with_entity_id": sum(1 for model in inv.models if model.has_entity_id),
            "routes_with_isolation": sum(
                1 for route in inv.routes if route.has_isolation_decl
            ),
            "routes_without_isolation": sum(
                1 for route in inv.routes if not route.has_isolation_decl
            ),
        },
        "gaps": {
            "routes_without_isolation": [
                {
                    "module": route.module,
                    "function": route.function,
                    "method": route.method,
                    "path": route.path,
                    "line": route.line,
                }
                for route in inv.routes
                if not route.has_isolation_decl
            ],
            "models_without_entity_id": [
                {"module": model.module, "class_name": model.class_name}
                for model in inv.models
                if not model.has_entity_id
            ],
        },
        "models": models,
        "routers": routers,
        "routes": routes,
    }
