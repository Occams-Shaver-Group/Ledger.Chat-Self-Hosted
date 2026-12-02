"""Entity context binding (T6): turn a request into the scope T3 filters by.

WHAT THIS IS
------------
:func:`bind_entity_scope` is a FastAPI dependency.  :class:`PermissionRoute`
adds it to every route whose declaration says ``entity:required`` or
``entity:optional``, and it does the one thing T3 could not do for itself:
decide *which* entity the request is acting for, and install that decision in
:data:`~src.tenancy.scope_enforcement.current_entity_scope` for the duration of
the request.

T3 built the filter and a switch nobody threw.  This is the hand that throws
it -- and, more importantly, the only place that decides the value.

WHERE THE ENTITY COMES FROM
---------------------------
Two signals, and they must agree:

1. the ``X-Entity-Id`` header -- canonical, uniform, works on every route;
2. the ``entity_id`` query parameter -- how callers already pass it.

If both are present and name different entities the request is refused with
400.  Choosing one would be a policy a caller could exploit by sending both;
refusing is the only answer that cannot smuggle a second entity past a client
that believes it is bound to the first.  A blank value is treated as absent --
proxies add empty headers, and an empty header is not a request for entity ``""``.

THE BODY IS NOT READ, DELIBERATELY
----------------------------------
A dependency that consumed ``request.body()`` would take a second copy of a
possibly large upload and would put this module in the request-parsing
business.  Several routes carry ``entity_id`` in the JSON body instead.  Those
are bounded by the scope *rather than* by the body: T3's listener ANDs the
current scope onto every ORM statement, so a body naming a different entity
reads and writes zero rows instead of crossing over.  The body signal is not
ignored -- it is redundant, and where it disagrees the scope wins, which is
the safe direction.  The cost of that direction is silence: a caller who
sends the wrong entity in the body gets an empty result, not an error.

WHAT THIS DOES NOT PROVE
------------------------
Roles are tenant-wide (T5b).  A user entitled to the tenant may therefore name
*any* entity of that tenant, and this module will bind it.  Entity scope is a
**correctness** boundary -- no query can accidentally read across companies --
not an **authorization** boundary between two users of the same tenant.
Per-entity membership is the deferred refinement T5b named.  Calling this
"users cannot see each other's companies" would be a false claim; it is
"queries cannot silently span companies".

MODES
-----
The same ``ENTITY_SCOPE_MODE`` that T3's listener reads, read here *at request
time* so ``off`` stays a true no-op and a test can flip modes in one process:

===========  ============================================================
``off``      the dependency returns immediately; nothing is bound and
             ``X-Entity-Id`` is not even looked at.  Behaviour is exactly
             what it was before T6.
``log``      the entity is bound when one is supplied.  A route that requires
             an entity and gets none is allowed through, and T3's listener
             records each unscoped statement in
             :func:`~src.tenancy.scope_enforcement.violations` -- one
             evidence bucket, per statement, not a second list of routes.
``enforce``  the entity is bound, and a ``entity:required`` route with no
             entity is refused with 400 before the handler runs.
===========  ============================================================

WHY THE EVIDENCE BUCKET IS NOT DUPLICATED
-----------------------------------------
The obvious design gives this module its own "missing entity" list.  That
would be a second description of the same fact, and the two would drift.  The
listener already records *every* unscoped statement, with its SQL, which is
strictly more useful than a per-route flag: it names the query that escaped,
not the route that asked.  So `log` mode records nothing here and everything
there.

HONEST LIMIT
------------
The scope is a ``ContextVar`` (T3).  A request that hands work to a task or a
thread without copying the context loses it, and the listener then sees no
scope -- which in ``enforce`` raises rather than silently widening.  Loud, not
silent, but the operator meets it as a 500 on that route.
"""

from __future__ import annotations

import functools
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

from fastapi import HTTPException, Request, status

from src.tenancy.scope_enforcement import entity_scope, scope_mode

#: The canonical request header naming the entity a request acts for.
ENTITY_HEADER = "X-Entity-Id"

#: The query parameter callers already use, accepted so the header can be
#: introduced without a flag day.  Kept as a named constant because it is a
#: contract with the chat-ui proxy (F39), not an implementation detail.
ENTITY_QUERY_PARAM = "entity_id"

#: The declared scopes that bind an entity.  ``tenant`` and ``self`` routes
#: legitimately act across entities (listing companies, managing users) and
#: must never be bound; binding them would hide the rows they exist to show.
ENTITY_SCOPES: frozenset[str] = frozenset({"entity:required", "entity:optional"})


def _invalid(detail: str) -> HTTPException:
    """A 400 for a malformed or contradictory entity signal."""
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def _parse(value: str, source: str) -> uuid.UUID:
    """Parse one entity signal, naming its source when it is not a UUID."""
    try:
        return uuid.UUID(value)
    except ValueError:
        raise _invalid(f"{source} is not a valid entity id") from None


def resolve_entity_id(request: Any, *, required: bool) -> uuid.UUID | None:
    """Return the entity this request acts for, or ``None`` when it names none.

    Both signals are read and compared, never merely preferred: two different
    entities in one request is either a client bug or an attempt to widen it,
    and neither deserves a silent winner.

    ``required`` is passed only in ``enforce`` mode, so ``log`` can bind a
    missing entity as ``None`` and let the listener record the statements that
    consequently escape -- which is the whole point of measuring first.

    ``request`` is duck-typed: ``Request`` and ``WebSocket`` both expose
    ``headers`` and ``query_params``, which is all this reads.
    """
    header = (request.headers.get(ENTITY_HEADER) or "").strip()
    query = (request.query_params.get(ENTITY_QUERY_PARAM) or "").strip()
    # A path parameter named ``entity_id`` is a third signal. Several routes
    # spell the entity into the URL (``/entities/{entity_id}/tax-registrations``),
    # and before this they had to stay ``tenant``-scoped -- correct by their own
    # predicate, but unbound, so ``enforce`` would raise on their queries. The
    # T8 matrix found that; accepting the path signal is what lets them declare
    # the truth instead of being exempted.
    path = str(request.path_params.get(ENTITY_QUERY_PARAM) or "").strip()

    from_header = _parse(header, ENTITY_HEADER) if header else None
    from_query = _parse(query, f"{ENTITY_QUERY_PARAM} query parameter") if query else None
    from_path = _parse(path, f"{ENTITY_QUERY_PARAM} path parameter") if path else None

    named = {
        source: value
        for source, value in (
            (ENTITY_HEADER, from_header),
            ("query", from_query),
            ("path", from_path),
        )
        if value is not None
    }
    if len(set(named.values())) > 1:
        raise _invalid(
            "the request names more than one entity ("
            + ", ".join(sorted(named))
            + "); they must agree"
        )

    entity_id = from_header if from_header is not None else from_query
    if entity_id is None:
        entity_id = from_path

    if entity_id is None and required:
        raise _invalid(
            f"this route acts for one entity; send {ENTITY_HEADER}"
            f" (preferred) or the {ENTITY_QUERY_PARAM} query parameter"
        )
    return entity_id


def bind_entity_scope(declared: str) -> Callable[..., Any]:
    """Return the dependency that binds an entity for a ``declared`` scope.

    ``declared`` is a route's :data:`~src.tenancy.scope.Scope`; only the two
    ``entity:`` values are accepted and anything else raises here, at route
    construction (import time), rather than silently binding nothing at
    request time.

    Built once per route, at import time, by :class:`PermissionRoute` -- the
    closure carries the declaration so the dependency never has to re-read it
    from the request.  The *mode* is still read per request, so one process can
    be switched between ``off``, ``log`` and ``enforce`` without rebuilding the
    route table.
    """
    if declared not in ENTITY_SCOPES:
        raise ValueError(
            f"bind_entity_scope: {declared!r} is not an entity scope; "
            f"expected one of {sorted(ENTITY_SCOPES)}"
        )
    must_have_entity = declared == "entity:required"

    async def entity_binding(request: Request) -> AsyncIterator[None]:
        mode = scope_mode()
        if mode == "off":
            # Not even the header is read: ``off`` must cost nothing and change
            # nothing, exactly as T3's listener returns before inspecting.
            yield
            return

        entity_id = resolve_entity_id(request, required=must_have_entity and mode == "enforce")
        with entity_scope(entity_id):
            yield

    return entity_binding


def websocket_entity_scope(handler: Callable[..., Any]) -> Callable[..., Any]:
    """Bind the entity for a WebSocket handler that ``PermissionRoute`` cannot reach.

    WHY THIS EXISTS
    ---------------
    :class:`PermissionRoute` is an ``APIRoute``.  A WebSocket route is built as
    a different route class and therefore gets none of the dependencies
    ``PermissionRoute`` appends -- no permission check, no attribution actor,
    and no entity binding.  The chat socket declares ``scope="entity:required"``
    in the manifest, so without this its declaration would be true on paper and
    unenforced at runtime: exactly the "the description is the defect" shape
    the tenancy programme keeps removing.

    This decorator does the one job that belongs to T6 -- install the scope --
    and sets ``__entity_scope_bound__`` so a test can prove the declaration is
    not merely aspirational.

    ORDER MATTERS, AND T2 DECIDES IT.  It sits *above* ``@isolated``, so
    ``@isolated`` is still immediately above ``def`` -- the rule
    ``decl_order_ok`` enforces for every route in the tree.  ``functools.wraps``
    copies the wrapped function's ``__dict__``, so the ``__isolation__`` value
    that ``@isolated`` stamped on the inner function is present on the wrapper
    that the router registers.

    WHAT IT STILL DOES NOT DO
    -------------------------
    It does not enforce ``module``/``access``.  The chat socket's permission
    check is a T4 gap, not a T6 one, and closing it changes chat authorization
    -- a dedicated review, not a side effect of scoping.  It is recorded in
    ``docs/contracts/T6-tenant-context.md`` and belongs to T7's trust boundary.
    """

    @functools.wraps(handler)
    async def bound(websocket: Any, *args: Any, **kwargs: Any) -> Any:
        mode = scope_mode()
        if mode == "off":
            return await handler(websocket, *args, **kwargs)

        # ``required=False`` and the check below, rather than letting
        # ``resolve_entity_id`` raise: an ``HTTPException`` in a WebSocket
        # handler is not a 400, it is a broken handshake.  A socket refuses by
        # closing before ``accept``, so the two failure modes are translated
        # here -- malformed signal and (in ``enforce``) a missing one.
        try:
            entity_id = resolve_entity_id(websocket, required=False)
        except HTTPException:
            await websocket.close(code=4400)
            return None

        if entity_id is None and mode == "enforce":
            await websocket.close(code=4400)
            return None

        with entity_scope(entity_id):
            return await handler(websocket, *args, **kwargs)

    bound.__entity_scope_bound__ = True  # type: ignore[attr-defined]
    return bound


__all__ = [
    "ENTITY_HEADER",
    "ENTITY_QUERY_PARAM",
    "ENTITY_SCOPES",
    "bind_entity_scope",
    "resolve_entity_id",
    "websocket_entity_scope",
]
