"""Tenant provisioning (T6b): create and drop a customer's database.

WHAT THIS IS
------------
:func:`provision_tenant` and :func:`deprovision_tenant` orchestrate a lifecycle;
:class:`PostgresTenantAdmin` is the only part that talks to a Postgres server as
an administrator, and it is behind :class:`TenantAdmin` so the orchestration can
be tested without one.

THE ORDER IS THE SAFETY
-----------------------
Provisioning creates the database, migrates it, then flips the registry row to
``active`` -- in that order, and the row exists as ``provisioning`` from the
start.  Resolution refuses every status but ``active``, so a half-built tenant
can never serve a request: there is no window in which the database exists but
the schema does not, *and* is reachable.

Deprovisioning flips the row to ``dropped`` **before** dropping the database.
The opposite order would leave a window where the registry still says ``active``
and the database is gone -- requests would fail with a connection error instead
of a clean 404.  Mark first, then destroy.

FAILURE COMPENSATES
-------------------
If migration fails the database is dropped and the row removed, so ``provision``
is atomic by compensation and simply retryable.  A half-migrated database that
nobody can use, registered under a slug nobody can reuse, is worse than none.
No data is lost by this: it is the *first* provision, so the database contains
nothing but the partial schema.

WHY THE IDENTIFIER IS VALIDATED, NOT PARAMETERISED
--------------------------------------------------
``CREATE DATABASE`` takes an identifier, not a bind parameter.  Every database
name therefore passes :func:`validate_database_name` before it reaches SQL, and
the Postgres implementation quotes it as well.  Validation is the guarantee;
quoting is the second lock.  This is the one place in the application where a
string reaches DDL, so it is the one place that must not rely on a caller having
been careful.

WHAT IS NOT TESTED HERE
-----------------------
``CREATE DATABASE`` and ``DROP DATABASE`` need a Postgres server, and this
machine has none.  The orchestration below is tested against a fake admin; the
SQL in :class:`PostgresTenantAdmin` is reviewed and asserted as statements, not
executed.  ``docs/contracts/T6b-tenant-databases.md`` records that gap rather
than claiming the gate in full.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from src.tenancy.tenant_db import database_name_for, database_url_for
from src.tenancy.tenant_resolution import TenantNotFound, TenantRecord, validate_slug

#: A Postgres identifier that is safe to place in DDL unquoted *and* after
#: quoting.  Deliberately stricter than the slug rule: a database name is
#: derived, so nothing legitimate needs a hyphen or a leading digit.
_DATABASE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")

#: The maintenance database every Postgres cluster has.  Connections that create
#: or drop other databases are made to this one.
MAINTENANCE_DATABASE = "postgres"


class ProvisioningError(RuntimeError):
    """A tenant could not be provisioned or dropped."""


class TenantAdmin(Protocol):
    """The administrative operations a tenant lifecycle needs.

    Kept to three methods so a fake is trivial and the real one is small enough
    to review line by line -- which matters, because this is the only interface
    that issues DDL.
    """

    async def database_exists(self, name: str) -> bool: ...

    async def create_database(self, name: str) -> None: ...

    async def drop_database(self, name: str) -> None: ...


def validate_database_name(name: str) -> str:
    """Return ``name`` unchanged, or raise ``ValueError``."""
    if not _DATABASE_NAME.match(name):
        raise ValueError(
            f"{name!r} is not a safe database name; expected "
            "^[a-z_][a-z0-9_]{0,62}$"
        )
    return name


class PostgresTenantAdmin:
    """``CREATE``/``DROP DATABASE`` against the control cluster.

    ``CREATE DATABASE`` cannot run inside a transaction, so the engine uses
    ``AUTOCOMMIT``.  Dropping terminates the tenant's remaining sessions first:
    Postgres refuses to drop a database with live connections, and the natural
    failure of that refusal is a half-dropped tenant.
    """

    def __init__(self, control_url: str) -> None:
        self._control_url = control_url

    def _engine(self) -> Any:
        from sqlalchemy.ext.asyncio import create_async_engine

        return create_async_engine(
            database_url_for(self._control_url, MAINTENANCE_DATABASE),
            isolation_level="AUTOCOMMIT",
            pool_pre_ping=True,
        )

    async def database_exists(self, name: str) -> bool:
        from sqlalchemy import text

        validate_database_name(name)
        engine = self._engine()
        try:
            async with engine.connect() as connection:
                result = await connection.execute(
                    text("SELECT 1 FROM pg_database WHERE datname = :name"),
                    {"name": name},
                )
                return result.scalar_one_or_none() is not None
        finally:
            await engine.dispose()

    async def create_database(self, name: str) -> None:
        from sqlalchemy import text

        validate_database_name(name)
        engine = self._engine()
        try:
            async with engine.connect() as connection:
                # The identifier is validated above and quoted here; a bind
                # parameter is not available for DDL.
                await connection.execute(text(f'CREATE DATABASE "{name}"'))
        finally:
            await engine.dispose()

    async def drop_database(self, name: str) -> None:
        from sqlalchemy import text

        validate_database_name(name)
        engine = self._engine()
        try:
            async with engine.connect() as connection:
                await connection.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                        "WHERE datname = :name AND pid <> pg_backend_pid()"
                    ),
                    {"name": name},
                )
                await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        finally:
            await engine.dispose()


@dataclass(frozen=True)
class ProvisionedTenant:
    """What a successful provision returns."""

    slug: str
    database_name: str
    created: bool


async def provision_tenant(
    *,
    slug: str,
    name: str,
    admin: TenantAdmin,
    session_factory: Callable[[], Any],
    migrate: Callable[[str], None],
) -> ProvisionedTenant:
    """Create a tenant database, migrate it, then make it resolvable.

    ``session_factory`` yields an ``AsyncSession`` on the **control** database;
    ``migrate`` takes a database name and brings it to head.  Both are injected
    so the orchestration is testable without Postgres and without Alembic.
    """
    from sqlalchemy import select

    from src.models.tenant import Tenant

    validate_slug(slug)
    database_name = database_name_for(slug)
    validate_database_name(database_name)

    async with session_factory() as session:
        existing = (
            await session.execute(select(Tenant).where(Tenant.slug == slug))
        ).scalar_one_or_none()

    if existing is not None and existing.status == "active":
        raise ProvisioningError(f"tenant {slug!r} is already active")
    if existing is not None and existing.status in ("suspended", "dropped"):
        raise ProvisioningError(
            f"tenant {slug!r} exists with status {existing.status!r}; "
            "resuming a suspended or dropped tenant is a deliberate operator "
            "action, not a re-provision"
        )

    # Record the intent before doing anything irreversible: a crash mid-provision
    # leaves a ``provisioning`` row that resolution refuses and that a re-run
    # resumes, rather than an orphan database nothing has a record of.
    if existing is None:
        async with session_factory() as session:
            session.add(
                Tenant(
                    slug=slug,
                    name=name,
                    database_name=database_name,
                    status="provisioning",
                )
            )
            await session.commit()
        created = True
    else:
        created = False

    try:
        if not await admin.database_exists(database_name):
            await admin.create_database(database_name)
        await asyncio.to_thread(migrate, database_name)

        async with session_factory() as session:
            row = (
                await session.execute(select(Tenant).where(Tenant.slug == slug))
            ).scalar_one()
            row.status = "active"
            await session.commit()
    except Exception:
        # Compensate: destroy the partial database and forget the row, so the
        # same slug can be provisioned again cleanly.
        await admin.drop_database(database_name)
        async with session_factory() as session:
            row = (
                await session.execute(select(Tenant).where(Tenant.slug == slug))
            ).scalar_one_or_none()
            if row is not None:
                await session.delete(row)
                await session.commit()
        raise

    from src.tenancy.tenant_resolution import get_cache

    cache = get_cache()
    if cache is not None:
        cache.invalidate(slug)
    return ProvisionedTenant(slug=slug, database_name=database_name, created=created)


async def deprovision_tenant(
    *,
    slug: str,
    admin: TenantAdmin,
    session_factory: Callable[[], Any],
    confirm_slug: str,
) -> None:
    """Stop resolving a tenant, then drop its database.

    ``confirm_slug`` must equal ``slug``.  Deleting a customer's books is not an
    operation to reach through a shell history by accident, and a boolean flag
    is too easy to pass by default.
    """
    from sqlalchemy import select

    from src.models.tenant import Tenant

    if confirm_slug != slug:
        raise ProvisioningError(
            f"confirm_slug {confirm_slug!r} does not match slug {slug!r}"
        )
    validate_slug(slug)

    async with session_factory() as session:
        row = (
            await session.execute(select(Tenant).where(Tenant.slug == slug))
        ).scalar_one_or_none()
        if row is None:
            raise TenantNotFound(f"unknown tenant {slug!r}")
        database_name = row.database_name
        if row.status == "dropped":
            # Idempotent: the row is a tombstone and the database is expected to
            # be gone.  Dropping again is a no-op, not an error.
            return
        row.status = "dropped"
        await session.commit()

    from src.tenancy.tenant_resolution import get_cache

    cache = get_cache()
    if cache is not None:
        cache.invalidate(slug)

    await admin.drop_database(database_name)


def record_for(row: Any) -> TenantRecord:
    """Adapt a registry row to the detached record resolution caches."""
    return TenantRecord(
        slug=row.slug, database_name=row.database_name, status=row.status
    )


__all__ = [
    "MAINTENANCE_DATABASE",
    "PostgresTenantAdmin",
    "ProvisionedTenant",
    "ProvisioningError",
    "TenantAdmin",
    "deprovision_tenant",
    "provision_tenant",
    "record_for",
    "validate_database_name",
]
