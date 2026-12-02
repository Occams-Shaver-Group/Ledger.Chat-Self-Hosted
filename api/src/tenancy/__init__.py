"""AST-based tenancy inventory (T1), route declarations (T2) and entity scope (T3).

Re-exports the public surface of :mod:`src.tenancy.inventory` -- the read-only scanner --
of :mod:`src.tenancy.scope` -- the ``@isolated`` decorator that records a route's
intended isolation contract -- and of :mod:`src.tenancy.scope_enforcement` -- the
``EntityScoped`` mixin and the inert-unless-armed session hook.  Importing this package
reads no application state, builds no database engine and makes no network call: the
scanner is pure ``ast`` over source files, the decorator only attaches metadata, and the
scope hook does nothing until ``ENTITY_SCOPE_MODE`` is set away from ``off``.
"""

from __future__ import annotations

from .inventory import (
    Inventory,
    ModelInfo,
    RouteInfo,
    RouterInfo,
    ScanError,
    as_json,
    scan,
    summarise,
)
from .scope import (
    ACCESS_VALUES,
    AUTH_VALUES,
    SCOPE_VALUES,
    Auth,
    Isolation,
    Scope,
    isolated,
)
from .scope_enforcement import (
    VALID_SCOPE_MODES,
    EntityScoped,
    ScopeMode,
    ScopeViolation,
    UnscopedQuery,
    clear,
    clear_violations,
    current_entity_scope,
    entity_scope,
    scope_mode,
    violations,
)

__all__ = [
    "ACCESS_VALUES",
    "AUTH_VALUES",
    "SCOPE_VALUES",
    "VALID_SCOPE_MODES",
    "Auth",
    "EntityScoped",
    "Inventory",
    "Isolation",
    "ModelInfo",
    "RouteInfo",
    "RouterInfo",
    "ScanError",
    "Scope",
    "ScopeMode",
    "ScopeViolation",
    "UnscopedQuery",
    "as_json",
    "clear",
    "clear_violations",
    "current_entity_scope",
    "entity_scope",
    "isolated",
    "scan",
    "scope_mode",
    "summarise",
    "violations",
]
