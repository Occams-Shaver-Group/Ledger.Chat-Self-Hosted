"""AST-based tenancy isolation inventory (T1) and route declarations (T2).

Re-exports the public surface of :mod:`src.tenancy.inventory` -- the read-only scanner --
and of :mod:`src.tenancy.scope` -- the ``@isolated`` decorator that records a route's
intended isolation contract.  Importing this package reads no application state, builds no
database engine and makes no network call: the scanner is pure ``ast`` over source files,
and the decorator only attaches metadata (it enforces nothing; that is T3/T4).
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

__all__ = [
    "ACCESS_VALUES",
    "AUTH_VALUES",
    "SCOPE_VALUES",
    "Auth",
    "Inventory",
    "Isolation",
    "ModelInfo",
    "RouteInfo",
    "RouterInfo",
    "ScanError",
    "Scope",
    "as_json",
    "isolated",
    "scan",
    "summarise",
]
