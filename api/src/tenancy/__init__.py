"""Tenancy: inventory (T1), route declarations (T2), entity scope (T3), attribution (T5a).

Re-exports the public surface of :mod:`src.tenancy.inventory` -- the read-only scanner --
of :mod:`src.tenancy.scope` -- the ``@isolated`` decorator that records a route's
intended isolation contract -- of :mod:`src.tenancy.scope_enforcement` -- the
``EntityScoped`` mixin and the inert-unless-armed session hook -- and of
:mod:`src.tenancy.attribution` -- the ``AttributedMixin`` and the ``created_by``
stamping hook.  Importing this package reads no application state, builds no database
engine and makes no network call: the scanner is pure ``ast`` over source files, the
decorator only attaches metadata, and both session hooks are harmless without an
explicit mode/actor.

Attribution's ``violations``/``clear_violations`` mirror T3's names and are therefore
re-exported as ``attribution_violations``/``clear_attribution_violations``; import them
from :mod:`src.tenancy.attribution` directly to use the unprefixed names.
"""

from __future__ import annotations

from .attribution import (
    VALID_ATTRIBUTION_MODES,
    AttributedMixin,
    AttributionMode,
    AttributionViolation,
    MissingActor,
    actor_scope,
    attribution_mode,
    current_actor,
)
from .attribution import clear_violations as clear_attribution_violations
from .attribution import violations as attribution_violations
from .context import (
    ENTITY_HEADER,
    ENTITY_QUERY_PARAM,
    ENTITY_SCOPES,
    bind_entity_scope,
    resolve_entity_id,
    websocket_entity_scope,
)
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
    "ENTITY_HEADER",
    "ENTITY_QUERY_PARAM",
    "ENTITY_SCOPES",
    "SCOPE_VALUES",
    "VALID_ATTRIBUTION_MODES",
    "VALID_SCOPE_MODES",
    "AttributedMixin",
    "AttributionMode",
    "AttributionViolation",
    "Auth",
    "EntityScoped",
    "Inventory",
    "Isolation",
    "MissingActor",
    "ModelInfo",
    "RouteInfo",
    "RouterInfo",
    "ScanError",
    "Scope",
    "ScopeMode",
    "ScopeViolation",
    "UnscopedQuery",
    "actor_scope",
    "as_json",
    "attribution_mode",
    "attribution_violations",
    "bind_entity_scope",
    "clear",
    "clear_attribution_violations",
    "clear_violations",
    "current_actor",
    "current_entity_scope",
    "entity_scope",
    "isolated",
    "resolve_entity_id",
    "scan",
    "scope_mode",
    "summarise",
    "violations",
    "websocket_entity_scope",
]
