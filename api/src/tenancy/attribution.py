"""Actor attribution (T5a): who created a financial row.

WHAT THIS IS
------------
Three pieces, deliberately the same shape as T3's entity scope:

* :class:`AttributedMixin` -- a declarative mixin adding the ``created_by``
  column (FK ``users.id``, ``ON DELETE SET NULL``, indexed, nullable).
* :data:`current_actor` / :func:`actor_scope` -- the per-context user the
  current request is acting as.
* a ``before_flush`` listener that stamps ``created_by`` from the current
  actor on every new object that carries the attribute and no value.

WHY THERE IS NO SERVICE THREADING
---------------------------------
Writes happen in services, schedulers, importers, workers and tests.  Almost
none of them have a ``current_user`` in scope, and the ones that do are not
where the row is built.  Threading a user through every call site would touch
dozens of signatures and would still be wrong: a nightly report has no user,
and stamping it with whoever happened to be in the process would be worse than
stamping nothing.  A ``ContextVar`` costs no signature, is copied correctly
into threads and tasks, and is absent -- not wrong -- where there is no actor.

WHY ``log`` IS THE DEFAULT
--------------------------
``enforce`` raises when a row would be written with no actor.  Schedulers,
importer paths, fixtures and the migration itself legitimately have no user,
so making ``enforce`` the default would break them on the first night.  A
default that breaks the scheduler is a default that gets replaced by an escape
hatch within a week -- and the escape hatch is the thing that makes the
evidence disappear.  ``log`` stamps when an actor is present, records when it
is not, and never fails the write, so the question "which writes still have no
actor?" can be answered from real traffic before anything is armed.

THE THREE MODES
---------------
======================  =====================================================
``ATTRIBUTION_MODE`` (read at call time)
======================  =====================================================
``off``                 listener returns; zero behaviour change
``log`` (default)       stamp when an actor is present; record a
                        :class:`AttributionViolation` when not; allow
``enforce``             stamp when an actor is present; raise
                        :class:`MissingActor` naming the model when not
======================  =====================================================

An unknown value is a ``ValueError`` naming the bad value.  Falling back to a
default would turn a typo into a silently unattributed ledger.

AN EXPLICIT VALUE ALWAYS WINS
-----------------------------
If the object already carries a ``created_by``, the listener does not touch
it.  An importer that knows the historic actor must not be overwritten by
whoever is logged in while the import runs.

HONEST LIMITS
-------------
* Core ``insert(Table)`` and raw SQL bypass the ORM flush entirely and are
  not stamped.  Neither carries an actor, so ``log`` would have nothing to
  record either.
* Only *new* objects are stamped.  An update never rewrites ``created_by``:
  the column means "who created this", not "who touched it last".
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, cast

from sqlalchemy import ForeignKey, event
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, Session, mapped_column

AttributionMode = Literal["off", "log", "enforce"]

#: The values ``ATTRIBUTION_MODE`` may take.  Anything else is an error.
VALID_ATTRIBUTION_MODES: frozenset[str] = frozenset({"off", "log", "enforce"})

_DEFAULT_ATTRIBUTION_MODE = "log"
_ENV_VAR = "ATTRIBUTION_MODE"
_CREATED_BY = "created_by"


class AttributedMixin:
    """Declarative mixin: ``created_by`` nullable, FK ``users.id``, indexed.

    Nullable for the same reason ``entity_id`` is: one schema serves
    self-hosted, where historical rows and rows written by a scheduler have no
    actor to invent.  ``ON DELETE SET NULL`` keeps the financial row when the
    person's account is removed -- the document matters, the account does not.

    The index name is SQLAlchemy's default ``ix_<table>_created_by``, which is
    also the name migration 055 creates, so the ORM and the database agree.
    """

    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="User who created this row; NULL = no actor (scheduler/importer/legacy)",
    )


current_actor: ContextVar[uuid.UUID | None] = ContextVar("current_actor", default=None)


class MissingActor(RuntimeError):
    """A row was about to be written in ``enforce`` mode with no actor set."""


@dataclass(frozen=True)
class AttributionViolation:
    """One new row the tripwire saw without an actor to stamp.

    ``model`` and ``table`` are kept so a test -- or an operator deciding
    whether enforcement is safe to arm -- can see *which* model escaped.  Only
    ``log`` mode records these: ``enforce`` raises instead, and ``off`` never
    reaches this code.
    """

    model: str
    table: str


#: Process-local evidence bucket for log mode.  Kept a plain list, mirroring
#: ``scope_enforcement.violations``: something a test can read and clear, not
#: an observer framework.
_VIOLATIONS: list[AttributionViolation] = []


def violations() -> tuple[AttributionViolation, ...]:
    """Return the violations recorded so far (copy, oldest first)."""
    return tuple(_VIOLATIONS)


def clear_violations() -> None:
    """Forget every recorded violation.  Tests call this before asserting."""
    _VIOLATIONS.clear()


def attribution_mode() -> AttributionMode:
    """Return ``off`` / ``log`` / ``enforce`` from the environment, at call time.

    Deliberately uncached: a test (or an operator) can switch modes in one
    process, and every flush re-reads the variable.  An unknown value raises
    ``ValueError`` naming it -- never a silent fall back to the default.
    """
    value = os.environ.get(_ENV_VAR, _DEFAULT_ATTRIBUTION_MODE)
    if value not in VALID_ATTRIBUTION_MODES:
        raise ValueError(
            f"{_ENV_VAR}={value!r} is not a valid attribution mode; "
            f"expected one of {sorted(VALID_ATTRIBUTION_MODES)}"
        )
    return cast(AttributionMode, value)


@contextmanager
def actor_scope(user_id: uuid.UUID | None) -> Iterator[None]:
    """Run the block with ``user_id`` as the current actor, then restore it.

    A token, not a snapshot of the previous value, so nested scopes unwind in
    the right order and an exception cannot leave a stale actor installed.
    """
    token = current_actor.set(user_id)
    try:
        yield
    finally:
        current_actor.reset(token)


def _describe(obj: Any) -> tuple[str, str]:
    """Return ``(class name, table name)`` for a pending ORM object."""
    cls = type(obj)
    table = getattr(cls, "__tablename__", cls.__name__)
    return cls.__name__, str(table)


@event.listens_for(Session, "before_flush")
def _stamp_created_by(session: Session, flush_context: Any, instances: Any) -> None:
    """Stamp ``created_by`` on new attributed rows, or record/refuse the gap."""
    mode = attribution_mode()
    if mode == "off":
        return

    actor = current_actor.get()
    for obj in session.new:
        if not hasattr(type(obj), _CREATED_BY):
            continue
        if getattr(obj, _CREATED_BY, None) is not None:
            # An explicit value always wins: an importer that knows the
            # historic actor must not be overwritten by the logged-in user.
            continue

        if actor is not None:
            obj.created_by = actor
            continue

        model, table = _describe(obj)
        if mode == "log":
            _VIOLATIONS.append(AttributionViolation(model=model, table=table))
            continue

        raise MissingActor(
            f"{model} (table {table!r}) was flushed with no actor set; "
            f"set one with actor_scope(...) or declare ATTRIBUTION_MODE=log"
        )


__all__ = [
    "VALID_ATTRIBUTION_MODES",
    "AttributedMixin",
    "AttributionMode",
    "AttributionViolation",
    "MissingActor",
    "actor_scope",
    "attribution_mode",
    "clear_violations",
    "current_actor",
    "violations",
]
