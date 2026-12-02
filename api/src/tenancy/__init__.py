"""AST-based tenancy isolation inventory (T1).

Re-exports the public surface of :mod:`src.tenancy.inventory`.  Importing this package reads
no application state, builds no database engine and makes no network call -- the scanner is
pure ``ast`` over source files.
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

__all__ = [
    "Inventory",
    "ModelInfo",
    "RouteInfo",
    "RouterInfo",
    "ScanError",
    "as_json",
    "scan",
    "summarise",
]
