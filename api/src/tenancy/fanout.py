"""Alembic fan-out (T6b): is every tenant database at the same head?

WHAT THIS IS
------------
One question, asked of every tenant database: *which revision is this on, and
is that head?*  :func:`report_drift` answers it; :func:`upgrade_target` acts on
it.  Neither iterates the registry itself -- the caller supplies the targets --
so the reporting can be tested against SQLite databases without a registry, a
Postgres server or this application's migration chain.

WHY IT SEPARATES "UNMIGRATED" FROM "ERROR"
------------------------------------------
Both look like a failed read, and they call for opposite responses.  An
*unmigrated* database is a fresh tenant whose ``alembic_version`` table does not
exist yet: expected, and ``upgrade`` fixes it.  An *error* is an unreachable
database: ``upgrade`` will fail too, and running it as part of a deploy turns
one broken tenant into a failed deployment for all of them.  The distinction is
made by asking the same connection a second question (``SELECT 1``): if the
connection works and the version read did not, the table is missing.  That is
dialect-neutral, unlike matching an error string.

WHY THE UPGRADE RUNS IN A THREAD
--------------------------------
``alembic.command.upgrade`` is synchronous, and ``alembic/env.py`` runs
``asyncio.run`` internally.  Calling it from inside a running event loop raises
``RuntimeError: asyncio.run() cannot be called from a running event loop``, so
the call is pushed to a worker thread.  The database URL travels in
``Config.attributes``, not in the environment, so a concurrent request in the
same process cannot be redirected to the tenant being migrated.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

#: Where this application's migration chain lives.
API_DIR = Path(__file__).resolve().parents[2]
DEFAULT_SCRIPT_LOCATION = API_DIR / "alembic"

DriftState = Literal["current", "behind", "unmigrated", "error"]

#: What a *read* can conclude.  ``ok`` means the revision was read and no
#: comparison has been made yet -- it is not a drift state, and conflating the
#: two is how a fresh migration gets reported as "unmigrated" while sitting at
#: head.
ReadState = Literal["ok", "unmigrated", "error"]


@dataclass(frozen=True)
class TenantTarget:
    """One database to ask about."""

    slug: str
    database_name: str
    url: str


@dataclass(frozen=True)
class DriftReport:
    """One tenant's answer."""

    slug: str
    database_name: str
    current: str | None
    head: str | None
    state: DriftState
    detail: str = ""

    @property
    def at_head(self) -> bool:
        return self.state == "current"


def head_revision(script_location: str | Path | None = None) -> str | None:
    """Return the head revision in the migration scripts, or ``None``."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option(
        "script_location", str(script_location or DEFAULT_SCRIPT_LOCATION)
    )
    heads = ScriptDirectory.from_config(config).get_heads()
    if not heads:
        return None
    # A single head is the invariant the chain is expected to hold; more than
    # one means a branch was left unmerged, and reporting the first would hide
    # it.  Say so instead.
    if len(heads) > 1:
        raise RuntimeError(
            "migration scripts have multiple heads "
            f"({', '.join(sorted(heads))}); merge them before reading drift"
        )
    return heads[0]


async def read_current_revision(url: str) -> tuple[str | None, ReadState, str]:
    """Return ``(revision, read_state, detail)`` for one database URL.

    ``read_state`` is ``ok`` when the revision was read (no comparison to head
    has been made), ``unmigrated`` when the database is reachable but has no
    ``alembic_version`` table, and ``error`` when it cannot be read at all.

    An unreachable database returns ``error`` rather than raising: a drift
    report exists to *describe* a fleet, and a report that dies on the first
    broken member cannot describe anything.  Note that the connection itself
    fails before any query runs, so the guard has to wrap the connect, not just
    the read.
    """
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    try:
        engine = create_async_engine(url, pool_pre_ping=True)
    except Exception as exc:  # noqa: BLE001 - a bad URL is an error state
        return None, "error", f"{type(exc).__name__}: {exc}"

    try:
        async with engine.connect() as connection:
            try:
                result = await connection.execute(
                    text("SELECT version_num FROM alembic_version")
                )
                return result.scalar_one_or_none(), "ok", ""
            except Exception as exc:  # noqa: BLE001 - classified below
                # Was the connection fine and the table missing, or is the
                # database unreachable?  A second, trivial question answers it
                # without matching a dialect-specific error code.
                try:
                    await connection.execute(text("SELECT 1"))
                except Exception:  # noqa: BLE001 - the connection itself failed
                    return None, "error", f"{type(exc).__name__}: {exc}"
                return None, "unmigrated", ""
    except Exception as exc:  # noqa: BLE001 - connect failed outright
        return None, "error", f"{type(exc).__name__}: {exc}"
    finally:
        await engine.dispose()


async def report_drift(
    targets: Sequence[TenantTarget],
    *,
    head: str | None = None,
    reader: Callable[[str], Any] | None = None,
) -> list[DriftReport]:
    """Return one report per target, in the order given.

    ``reader`` is injectable so a test can drive every state without a database;
    it defaults to :func:`read_current_revision`.
    """
    read = reader or read_current_revision
    resolved_head = head if head is not None else head_revision()

    reports: list[DriftReport] = []
    for target in targets:
        current, state, detail = await read(target.url)
        if state != "ok":
            # ``unmigrated`` and ``error`` are terminal: there is no revision to
            # compare with head, and inventing one would be the guess this
            # function exists to avoid.
            reports.append(
                DriftReport(
                    slug=target.slug,
                    database_name=target.database_name,
                    current=current,
                    head=resolved_head,
                    state=state,
                    detail=detail,
                )
            )
            continue
        final: DriftState = (
            "current" if resolved_head is not None and current == resolved_head else "behind"
        )
        reports.append(
            DriftReport(
                slug=target.slug,
                database_name=target.database_name,
                current=current,
                head=resolved_head,
                state=final,
            )
        )
    return reports


def upgrade_target(url: str, script_location: str | Path | None = None) -> None:
    """Bring one database to head.  **Synchronous, and unsafe inside a loop.**

    ``alembic/env.py`` calls ``asyncio.run`` internally, so calling this from a
    coroutine raises ``RuntimeError: asyncio.run() cannot be called from a
    running event loop``.  Async callers want :func:`upgrade_one`, which pushes
    it to a worker thread; this function exists for a sync CLI.
    """
    from alembic.config import Config

    from alembic import command

    config = Config()
    config.set_main_option(
        "script_location", str(script_location or DEFAULT_SCRIPT_LOCATION)
    )
    config.attributes["database_url"] = url
    command.upgrade(config, "head")


async def upgrade_one(
    target: TenantTarget, script_location: str | Path | None = None
) -> None:
    """Bring one database to head from async code."""
    import asyncio

    await asyncio.to_thread(upgrade_target, target.url, script_location)


async def upgrade_targets(
    targets: Sequence[TenantTarget],
    *,
    script_location: str | Path | None = None,
    upgrader: Callable[[TenantTarget, Any], Awaitable[None]] | None = None,
) -> list[tuple[str, str | None]]:
    """Upgrade each target, returning ``(slug, error)`` for the ones that failed.

    One failure does not stop the others: a single corrupt tenant must not block
    a deploy for every other customer.  The caller decides the exit code from
    the returned list.
    """
    upgrade = upgrader or (lambda target, location: upgrade_one(target, location))
    failures: list[tuple[str, str | None]] = []
    for target in targets:
        try:
            await upgrade(target, script_location)
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            failures.append((target.slug, f"{type(exc).__name__}: {exc}"))
    return failures


async def targets_from_registry(
    session_factory: Callable[[], Any], control_url: str
) -> list[TenantTarget]:
    """Return a target for every tenant whose status is ``active``.

    Only ``active``: a ``provisioning`` tenant is mid-migration by definition, a
    ``suspended`` one is deliberately out of service, and a ``dropped`` one has
    no database to ask.  Including any of them would make the drift report
    permanently red for a reason nobody intends to fix.
    """
    from sqlalchemy import select

    from src.models.tenant import ACTIVE_STATUS, Tenant
    from src.tenancy.tenant_db import database_url_for

    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(Tenant)
                    .where(Tenant.status == ACTIVE_STATUS)
                    .order_by(Tenant.slug)
                )
            )
            .scalars()
            .all()
        )
    return [
        TenantTarget(
            slug=row.slug,
            database_name=row.database_name,
            url=database_url_for(control_url, row.database_name),
        )
        for row in rows
    ]


__all__ = [
    "DEFAULT_SCRIPT_LOCATION",
    "DriftReport",
    "DriftState",
    "ReadState",
    "TenantTarget",
    "head_revision",
    "read_current_revision",
    "report_drift",
    "targets_from_registry",
    "upgrade_one",
    "upgrade_target",
    "upgrade_targets",
]
