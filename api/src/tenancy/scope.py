"""The ``@isolated`` route declaration (T2): it RECORDS intent and enforces NOTHING.

WHAT THIS DOES
--------------
It attaches an :class:`Isolation` value to a route function's ``__isolation__`` attribute:
whether the caller must be authenticated, how much of the ledger the handler may touch,
which permission-matrix module it belongs to, and whether it reads or writes.  The value is
what the AST inventory reads and what ``tests/fixtures/route_manifest.json`` records.

WHAT THIS DOES NOT DO
---------------------
It enforces nothing.  ``isolated(...)`` returns the function object unchanged -- it does not
wrap it, does not add a FastAPI dependency, does not alter ``__name__`` or ``__doc__``, and
cannot refuse a request.  A declaration is a promise, not a guard.  Enforcement arrives in
T3 (entity scoping and the write tripwire) and T4 (``require_module_access``); until then
this module is bookkeeping that the manifest test makes visible and reviewable.

That is deliberate: T2 must not change the behaviour of a single request.  For the same
reason this module imports nothing outside the standard library and imports no application
state.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeVar, cast

Auth = Literal["public", "authenticated"]
Scope = Literal["none", "self", "tenant", "entity:required", "entity:optional"]

AUTH_VALUES: frozenset[str] = frozenset({"public", "authenticated"})
SCOPE_VALUES: frozenset[str] = frozenset(
    {"none", "self", "tenant", "entity:required", "entity:optional"}
)
ACCESS_VALUES: frozenset[str] = frozenset({"read", "write"})

_F = TypeVar("_F", bound=Callable[..., object])


@dataclass(frozen=True)
class Isolation:
    """One route's recorded isolation contract.

    ``module`` is the permission-matrix module name (``None`` only for a route that belongs
    to no module, such as health); ``access`` is ``"read"`` or ``"write"``.
    """

    auth: Auth
    scope: Scope
    module: str | None
    access: str


def isolated(
    *,
    auth: Auth,
    scope: Scope,
    module: str | None = None,
    access: str = "read",
) -> Callable[[_F], _F]:
    """Return a decorator that records ``Isolation`` on a route function.

    The decorator sets ``__isolation__`` and returns the *same* function object: it is a
    no-op at request time.  It goes *below* the route decorator and immediately above
    ``def``, because ``@router.get`` registers whatever the decorator beneath it returns.

    The keyword values are validated when the decorator is built, so a typo fails at import
    time rather than becoming a silently wrong manifest entry.  Validation is about the
    declaration, not about a request: nothing here inspects a caller or a session.
    """
    if auth not in AUTH_VALUES:
        raise ValueError(f"isolated: unknown auth {auth!r}; expected one of {sorted(AUTH_VALUES)}")
    if scope not in SCOPE_VALUES:
        raise ValueError(f"isolated: unknown scope {scope!r}; expected one of {sorted(SCOPE_VALUES)}")
    if access not in ACCESS_VALUES:
        raise ValueError(
            f"isolated: unknown access {access!r}; expected one of {sorted(ACCESS_VALUES)}"
        )
    declaration = Isolation(auth=auth, scope=scope, module=module, access=access)

    def decorator(func: _F) -> _F:
        # ``func`` is a generic Callable; the attribute is the whole point of the decorator.
        cast(Any, func).__isolation__ = declaration
        return func

    return decorator


__all__ = ["ACCESS_VALUES", "AUTH_VALUES", "SCOPE_VALUES", "Auth", "Isolation", "Scope", "isolated"]
