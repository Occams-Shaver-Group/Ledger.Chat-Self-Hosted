"""Entity scope enforcement (T3): the mechanism, inert until somebody arms it.

WHAT THIS IS
------------
Three pieces that make an unscoped entity query *inexpressible* once armed:

* :class:`EntityScoped` -- a declarative mixin adding the ``entity_id`` column.
* :data:`current_entity_scope` / :func:`entity_scope` -- the per-context entity
  the current request or job is acting for.
* a ``do_orm_execute`` listener that injects ``with_loader_criteria`` on reads
  and ORM-enabled writes.

LOG BY DEFAULT (CHANGED BY T6)
------------------------------
T3 shipped this inert: the listener returned immediately unless somebody set
``ENTITY_SCOPE_MODE``, and nothing in the application set it.  T6 changed the
default to ``log``, because T6 is what started binding a real entity to each
request.  The moment a scope *can* be set, a mode that ignores it throws away
the only evidence about which queries are still unscoped.

``log`` is the safe middle.  It records and allows, so a background job with
no request -- a scheduler, an importer -- keeps working instead of raising on
its first read; a route that binds a scope is filtered; and a route that binds
none appears in :func:`violations` with its SQL.  ``enforce`` is the operator
step that follows, and it is deliberately *not* the default: it turns every
unscoped statement into a 500, and for a nightly scheduler that is an outage.

The listener still asks :func:`scope_mode` on *every* execute, so the mode is
never cached and one process can be switched without a restart.

THE THREE MODES
---------------
======================================  ======================================
``ENTITY_SCOPE_MODE`` (read at call time)
======================================  ======================================
``off``                                 listener returns; zero behaviour change
``log`` (default)                       criteria injected when a scope is set;
                                        a statement that cannot be scoped is
                                        recorded in :func:`violations` and
                                        allowed
``enforce``                             criteria injected when a scope is set;
                                        a statement that cannot be scoped
                                        raises :class:`UnscopedQuery`
======================================  ======================================

An unknown value is a ``ValueError`` naming the bad value.  Falling back to
``off`` would turn a typo into a silent regression of the whole isolation
layer, so the switch fails loud instead.

NO MAPPER REGISTRY
------------------
At execute time the listener inspects the entities actually involved in the
statement (``column_descriptions``, ``entity_description`` and the annotated
final FROMs) and applies criteria to each one that has an ``entity_id``
attribute.  A registry would need a circular import and would silently miss a
model added later; attribute detection cannot.

WRITES ARE REWRITTEN, NOT INSPECTED
-----------------------------------
SQLAlchemy 2.x applies ``with_loader_criteria`` to ORM-enabled UPDATE/DELETE as
well as to SELECT: the listener adds ``cls.entity_id == <current scope>`` to the
statement's WHERE clause, so the predicate that protects a write is the scope
the request actually has -- not whatever the caller remembered to type.  A
caller predicate naming a different entity is ANDed with the scope and matches
zero rows.  This was verified by executing such statements against SQLite
(``test_enforce_a_write_naming_another_entity_updates_zero_rows``), not
inferred from documentation.  The trade is deliberate: a mistaken write becomes
a silent no-op instead of a cross-entity mutation.

HONEST LIMITS
-------------
* Core ``select(Table)`` and ``text()`` bypass the mapper entirely and are not
  seen here (TENANCY-ISOLATION §4c bans them separately).  The same is true of
  a Core ``update(Table)``: with no ORM entity there is no attribute to attach
  criteria to, so in ``enforce`` it raises rather than running unbounded.
* The listener sees a *primary* statement.  A directly-queried child table
  without an ``entity_id`` column cannot be filtered -- which is why the
  contract gives every directly-queried child the column.
* A read in ``log`` mode with no scope is allowed unfiltered.  That is the
  point of the mode: it collects evidence, it does not protect.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import ForeignKey, event
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import (
    Mapped,
    Mapper,
    ORMExecuteState,
    Session,
    mapped_column,
    with_loader_criteria,
)

ScopeMode = Literal["off", "log", "enforce"]

#: The values ``ENTITY_SCOPE_MODE`` may take.  Anything else is an error.
VALID_SCOPE_MODES: frozenset[str] = frozenset({"off", "log", "enforce"})

_DEFAULT_SCOPE_MODE = "log"
_ENV_VAR = "ENTITY_SCOPE_MODE"
_ENTITY_ID = "entity_id"


class EntityScoped:
    """Declarative mixin: ``entity_id`` nullable, FK ``entities.id``, indexed.

    Nullable because one schema serves self-hosted, where NULL is the legacy
    global book.  Under ``DEPLOYMENT_MODE=cloud`` the tripwire treats NULL as a
    violation; the column itself does not encode deployment policy.

    The index name is SQLAlchemy's default ``ix_<table>_entity_id``, which is
    also the name migration 053 creates, so the ORM and the database agree.
    """

    entity_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("entities.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="Owning accounting entity; NULL = legacy/global scope",
    )


current_entity_scope: ContextVar[uuid.UUID | None] = ContextVar(
    "current_entity_scope", default=None
)


class UnscopedQuery(RuntimeError):
    """A scoped statement was executed without the entity predicate T3 requires."""


def scope_mode() -> ScopeMode:
    """Return ``off`` / ``log`` / ``enforce`` from the environment, at call time.

    Deliberately uncached: a test (or a worker that changes deployment policy)
    can switch modes in one process, and two threads of the same process can
    never disagree because each execute re-reads the variable.  An unknown
    value raises ``ValueError`` naming it -- never a silent fall back to off.
    """
    value = os.environ.get(_ENV_VAR, _DEFAULT_SCOPE_MODE)
    if value not in VALID_SCOPE_MODES:
        raise ValueError(
            f"{_ENV_VAR}={value!r} is not a valid scope mode; "
            f"expected one of {sorted(VALID_SCOPE_MODES)}"
        )
    return cast(ScopeMode, value)


@contextmanager
def entity_scope(entity_id: uuid.UUID | None) -> Iterator[None]:
    """Run the block with ``entity_id`` as the current scope, then restore it.

    A token, not a snapshot of the previous value, so nested scopes unwind in
    the right order and an exception cannot leave a stale scope installed.
    """
    token = current_entity_scope.set(entity_id)
    try:
        yield
    finally:
        current_entity_scope.reset(token)


@dataclass(frozen=True)
class ScopeViolation:
    """One statement the tripwire saw without the entity predicate it wanted.

    ``kind`` is ``"read"`` or ``"write"``; ``statement`` is the SQL text, kept
    so a failing test (or a log reader) can see *which* query escaped.  Only
    ``log`` mode records these: in ``enforce`` the statement is refused
    instead, and in ``off`` the listener never reaches this code.
    """

    mode: ScopeMode
    kind: Literal["read", "write"]
    reason: str
    statement: str


#: Process-local evidence bucket for log mode.  Kept a plain list because the
#: contract asks for something a test can read and clear, not an observer
#: framework; a test that wants isolation calls :func:`clear_violations`.
_VIOLATIONS: list[ScopeViolation] = []

#: How many violations are kept.  ``log`` used to be a test-only mode, where an
#: unbounded list is harmless; T6 makes it a deployment mode, and there an
#: unscoped read on a busy route appends a row *per statement, forever*, each
#: holding the full SQL text.  That is the shape of every unbounded in-process
#: buffer that has ever become an outage.  The cap keeps the useful head
#: (oldest first is the first code path an operator fixes) and
#: :func:`dropped_violations` keeps the magnitude honest.
MAX_RECORDED_VIOLATIONS = 1000

_DROPPED_VIOLATIONS = 0


def violations() -> tuple[ScopeViolation, ...]:
    """Return the violations recorded so far (copy, oldest first)."""
    return tuple(_VIOLATIONS)


def dropped_violations() -> int:
    """Return how many violations were dropped after the cap was reached.

    Non-zero means "there is more than the list shows", which is the one thing
    a cap must never hide.
    """
    return _DROPPED_VIOLATIONS


def clear_violations() -> None:
    """Forget every recorded violation.  Tests call this before asserting."""
    global _DROPPED_VIOLATIONS
    _VIOLATIONS.clear()
    _DROPPED_VIOLATIONS = 0


#: Short alias for the pair above; the contract names the pair "violations/clear".
clear = clear_violations


# ---------------------------------------------------------------------------
# Statement inspection
# ---------------------------------------------------------------------------


def _as_entity(value: Any) -> Any:
    """Normalise a ``Mapper`` annotation to its class; leave aliases alone."""
    if isinstance(value, Mapper):
        return value.class_
    return value


def _note_entity(found: list[Any], value: Any) -> None:
    """Append ``value`` when it is an ORM entity carrying ``entity_id``."""
    entity = _as_entity(value)
    if entity is None or not hasattr(entity, _ENTITY_ID):
        return
    if any(entity is existing for existing in found):
        return
    found.append(entity)


def _note_from(element: Any, found: list[Any]) -> None:
    """Harvest the entity (and join sides) behind a FROM clause.

    ORM-coerced tables are annotated with ``parententity``: a Mapper.  That is
    how ``select(func.count()).select_from(Model)`` -- which has no mapped
    column in ``column_descriptions`` -- still yields the model.
    """
    annotations = getattr(element, "_annotations", None) or {}
    _note_entity(found, annotations.get("parententity"))
    for attribute in ("left", "right"):
        side = getattr(element, attribute, None)
        if side is not None and side is not element:
            _note_from(side, found)


def _entities_in(statement: Any) -> list[Any]:
    """Return the ORM entities a statement touches, without a mapper registry."""
    found: list[Any] = []
    for description in getattr(statement, "column_descriptions", ()) or ():
        _note_entity(found, description.get("entity"))

    entity_description = getattr(statement, "entity_description", None)
    if entity_description:
        _note_entity(found, entity_description.get("entity"))

    get_final_froms = getattr(statement, "get_final_froms", None)
    if get_final_froms is not None:
        for from_clause in get_final_froms():
            _note_from(from_clause, found)
    return found


def _scope_criteria(entities: Sequence[Any], scope: uuid.UUID) -> tuple[Any, ...]:
    """Return one ``with_loader_criteria`` option per entity, pinned to ``scope``.

    Used for reads and for ORM-enabled UPDATE/DELETE alike: SQLAlchemy 2.x
    applies the criteria to a DML statement's WHERE clause, so the write is
    bounded by the *current* scope instead of a predicate the caller happened
    to write.  ``include_aliases`` covers ``aliased(...)`` targets.
    """
    return tuple(
        with_loader_criteria(entity, entity.entity_id == scope, include_aliases=True)
        for entity in entities
    )


def _record(kind: Literal["read", "write"], reason: str, statement: Any) -> None:
    global _DROPPED_VIOLATIONS
    if len(_VIOLATIONS) >= MAX_RECORDED_VIOLATIONS:
        _DROPPED_VIOLATIONS += 1
        return
    _VIOLATIONS.append(
        ScopeViolation(
            mode="log",
            kind=kind,
            reason=reason,
            statement=str(statement),
        )
    )


# ---------------------------------------------------------------------------
# The listener
# ---------------------------------------------------------------------------


@event.listens_for(Session, "do_orm_execute")
def _enforce_entity_scope(execute_state: ORMExecuteState) -> None:
    """Inject the entity predicate, or record/refuse a statement that lacks it."""
    mode = scope_mode()
    if mode == "off":
        return

    statement = execute_state.statement
    if execute_state.is_select:
        _enforce_read(execute_state, statement, mode)
    elif execute_state.is_update or execute_state.is_delete:
        _enforce_write(execute_state, statement, mode)


def _enforce_read(
    execute_state: ORMExecuteState, statement: Any, mode: ScopeMode
) -> None:
    entities = _entities_in(statement)
    if not entities:
        return

    scope = current_entity_scope.get()
    if scope is None:
        reason = "scoped read executed with no entity scope set"
        if mode == "log":
            _record("read", reason, statement)
            return
        raise UnscopedQuery(f"{reason}: {statement}")

    execute_state.statement = statement.options(*_scope_criteria(entities, scope))


def _enforce_write(
    execute_state: ORMExecuteState, statement: Any, mode: ScopeMode
) -> None:
    """Bound an UPDATE/DELETE by the current scope, or refuse to run it.

    There is no "did the caller write an ``entity_id`` predicate?" check: a
    predicate naming a *different* entity satisfied that check while still
    writing across entities, which is the defect this path exists to prevent.
    The scope is injected instead, so the caller's predicate (if any) is ANDed
    with the current scope and cannot widen it.
    """
    scope = current_entity_scope.get()
    if scope is None:
        reason = "write executed with no entity scope set"
        if mode == "log":
            _record("write", reason, statement)
            return
        raise UnscopedQuery(f"{reason}: {statement}")

    entities = _entities_in(statement)
    if not entities:
        # No ORM entity carrying entity_id: there is nothing to attach criteria
        # to, so the write cannot be proven bounded.  Loud, not silent.
        reason = "write targets no entity-scoped model, so the scope cannot be applied"
        if mode == "log":
            _record("write", reason, statement)
            return
        raise UnscopedQuery(f"{reason}: {statement}")

    execute_state.statement = statement.options(*_scope_criteria(entities, scope))


__all__ = [
    "MAX_RECORDED_VIOLATIONS",
    "VALID_SCOPE_MODES",
    "EntityScoped",
    "ScopeMode",
    "ScopeViolation",
    "UnscopedQuery",
    "clear",
    "clear_violations",
    "current_entity_scope",
    "dropped_violations",
    "entity_scope",
    "scope_mode",
    "violations",
]
