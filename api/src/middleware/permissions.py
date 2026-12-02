"""T4 permission enforcement, derived from each route's own declaration.

ENFORCEMENT IS DERIVED FROM THE DECLARATION
-------------------------------------------
:class:`PermissionRoute` reads ``endpoint.__isolation__`` -- the :class:`Isolation`
value T2's ``@isolated`` decorator attached -- and appends the matching
``require_module_access(module, access)`` dependency.  There is no second list of
routes to keep in sync: a route cannot be guarded by one list and described by
another, because the description *is* what guards it.

AN UNKNOWN MODULE FAILS AT IMPORT, NOT AT REQUEST TIME
------------------------------------------------------
If an ``authenticated`` route declares a ``module`` the matrix does not contain,
``strict_module_permission`` raises ``LookupError`` naming the module while the
route object is being constructed -- i.e. during import.  The alternative,
``check_module_permission``'s historical False-on-unknown, would deny *everyone*
(owner included) with a 403 indistinguishable from "you lack permission".  The
matrix forgetting a module is our bug and must be loud at build time.

MODES
-----
``PERMISSION_MODE`` is read from the environment *at call time* (never cached):

* ``enforce`` (default) -- append the denying dependency.
* ``log``               -- append a recording dependency; the request is allowed
                           and a :class:`WouldBeDenial` is kept in
                           :func:`would_be_denials` for a test or an operator.
* ``off``               -- append nothing.

An unknown value raises ``ValueError`` naming it, exactly as ``ENTITY_SCOPE_MODE``
does in :mod:`src.tenancy.scope_enforcement`.

Public routes (``auth == "public"``) and routes with no declaration at all --
FastAPI's own ``/docs`` and ``/openapi.json`` among them -- get no dependency,
and therefore no attribution actor either.

ATTRIBUTION RIDES THE SAME PATH
-------------------------------
An authenticated route also gets :func:`request_actor`, a dependency with a
``yield`` that installs the caller's id in
:data:`src.tenancy.attribution.current_actor` for the duration of the request
and resets it afterwards (exception included).  It is added exactly where a
permission dependency is added -- the only place a user is resolved -- so a
handler that creates a row stamps the person who asked for it.  Public routes
get nothing: there is no user to attribute, and a contextvar set there would
leak into whatever the worker handled next.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Literal, cast

from fastapi import Depends
from fastapi.routing import APIRoute

from src.middleware.auth import (
    check_module_permission,
    get_current_user,
    require_module_access,
    strict_module_permission,
)
from src.models.user import User
from src.tenancy.attribution import actor_scope
from src.tenancy.context import ENTITY_SCOPES, bind_entity_scope

PermissionMode = Literal["off", "log", "enforce"]

#: The values ``PERMISSION_MODE`` may take.  Anything else is an error.
VALID_PERMISSION_MODES: frozenset[str] = frozenset({"off", "log", "enforce"})

_DEFAULT_PERMISSION_MODE = "enforce"
_ENV_VAR = "PERMISSION_MODE"


def permission_mode() -> PermissionMode:
    """Return ``off`` / ``log`` / ``enforce`` from the environment, at call time.

    Deliberately uncached: a test or an operator can switch modes in one process,
    and every route construction re-reads the variable.  An unknown value raises
    ``ValueError`` naming it -- never a silent fall back to enforcing (or not).
    """
    value = os.environ.get(_ENV_VAR, _DEFAULT_PERMISSION_MODE)
    if value not in VALID_PERMISSION_MODES:
        raise ValueError(
            f"{_ENV_VAR}={value!r} is not a valid permission mode; "
            f"expected one of {sorted(VALID_PERMISSION_MODES)}"
        )
    return cast(PermissionMode, value)


@dataclass(frozen=True)
class WouldBeDenial:
    """One request ``log`` mode let through although the matrix would deny it.

    Kept so a test -- or an operator deciding whether to arm enforcement -- can
    see *which* role was refused *what* on *which* route, instead of guessing
    from a log line that only says "403".
    """

    module: str
    access: str
    role: str
    path: str


#: Process-local evidence bucket for log mode.  A plain list, mirroring
#: ``scope_enforcement.violations``: something a test can read and clear, not an
#: observer framework.
_WOULD_BE_DENIALS: list[WouldBeDenial] = []


def would_be_denials() -> tuple[WouldBeDenial, ...]:
    """Return the denials recorded so far (copy, oldest first)."""
    return tuple(_WOULD_BE_DENIALS)


def clear_would_be_denials() -> None:
    """Forget every recorded would-be denial.  Tests call this before asserting."""
    _WOULD_BE_DENIALS.clear()


#: Short aliases, matching the ``violations``/``clear`` pair in T3.
denials = would_be_denials
clear = clear_would_be_denials


async def request_actor(
    current_user: User = Depends(get_current_user),
) -> AsyncIterator[User]:
    """Install the authenticated caller as the attribution actor for this request.

    A dependency *with a yield*, not a bare set: the token is reset when the
    request ends -- including when the handler raises -- so the actor cannot
    leak into the next request the worker serves.  Added by
    :class:`PermissionRoute`, so it exists exactly where a user is resolved and
    never on a public route.
    """
    with actor_scope(current_user.id):
        yield current_user


def record_would_be_denial(
    *, module: str, access: str, role: str, path: str
) -> None:
    """Record one would-be denial in ``log`` mode.

    Public because the chat WebSocket has to use it: that route is a different
    route class, so ``PermissionRoute`` never runs for it and the recording
    dependency cannot be attached.  One recorder, one bucket -- a second list
    for the socket would be a second description of the same fact.
    """
    _WOULD_BE_DENIALS.append(
        WouldBeDenial(module=module, access=access, role=role, path=path)
    )


def _recording_module_access(module: str, access: str, path: str) -> Callable[..., Any]:
    """Dependency that records a would-be denial and allows the request."""

    async def module_recorder(
        current_user: User = Depends(get_current_user),
    ) -> User:
        role = getattr(current_user, "role", "<unknown>")
        if not check_module_permission(role, module, access):
            record_would_be_denial(module=module, access=access, role=role, path=path)
        return current_user

    return module_recorder


class PermissionRoute(APIRoute):
    """An APIRoute that enforces the endpoint's own isolation declaration.

    Reads ``endpoint.__isolation__``.  If ``auth == "authenticated"``, appends
    ``Depends(require_module_access(perm_module, access))``.  If the declared
    ``perm_module`` is absent from ``MODULE_PERMISSIONS``, raises at construction
    (import time), never at request time.

    A route with no declaration behaves exactly like a normal ``APIRoute`` -- that
    is what keeps FastAPI's own ``/docs``, ``/openapi.json`` and ``/redoc`` working.
    """

    def __init__(self, path: str, endpoint: Callable[..., Any], **kwargs: Any) -> None:
        isolation = getattr(endpoint, "__isolation__", None)
        added: list[Any] = []

        if isolation is not None and isolation.auth == "authenticated":
            # Strict, and unconditionally so: even in ``off`` mode a typo in a
            # declaration must fail the import rather than wait for enforcement
            # to be switched on.  Raises ``LookupError`` naming the module.
            row = strict_module_permission(isolation.module)
            if isolation.access not in row:
                raise LookupError(
                    f"permission matrix row for module {isolation.module!r} has no "
                    f"{isolation.access!r} action; declare it in MODULE_PERMISSIONS"
                )

            mode = permission_mode()
            if mode == "enforce":
                added.append(Depends(require_module_access(isolation.module, isolation.access)))
            elif mode == "log":
                added.append(
                    Depends(_recording_module_access(isolation.module, isolation.access, path))
                )
            # ``off`` adds nothing at all.

            if mode != "off":
                # Attribution rides the same authenticated path: the user is
                # resolved here, so this is the one place the actor can be set
                # without threading it through every handler.  In ``off`` a
                # user is never resolved, so there is no actor to install --
                # and ``off`` keeps its documented "append nothing" meaning.
                added.append(Depends(request_actor))

        if (
            isolation is not None
            and isolation.auth == "authenticated"
            and isolation.scope in ENTITY_SCOPES
        ):
            # T6: the entity the request acts for, bound for T3's listener.
            # Added unconditionally -- that is, not behind PERMISSION_MODE --
            # because it has its own switch (ENTITY_SCOPE_MODE) and must stay
            # independent of whether permissions are being recorded, enforced
            # or bypassed.  The dependency itself returns immediately in
            # ``off``, so today's behaviour is unchanged until that switch is
            # moved, and a test can move it without rebuilding the route table.
            added.append(Depends(bind_entity_scope(isolation.scope)))

        if added:
            dependencies = list(kwargs.get("dependencies") or [])
            dependencies.extend(added)
            kwargs["dependencies"] = dependencies

        super().__init__(path, endpoint, **kwargs)


__all__ = [
    "PermissionMode",
    "PermissionRoute",
    "VALID_PERMISSION_MODES",
    "WouldBeDenial",
    "clear",
    "clear_would_be_denials",
    "denials",
    "permission_mode",
    "record_would_be_denial",
    "request_actor",
    "would_be_denials",
]
