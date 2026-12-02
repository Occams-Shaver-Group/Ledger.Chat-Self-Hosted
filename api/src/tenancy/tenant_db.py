"""Per-tenant databases (T6b): engines, URLs and the session the request gets.

WHAT THIS IS
------------
Under T-D1 each hosted customer's books live in their own Postgres database.
This module owns the three things that follow from that:

* **URL derivation** -- the control URL (``DATABASE_URL``) with its database
  component replaced by the tenant's.
* **A per-database engine cache** -- one pool per tenant, created on first use,
  disposed at shutdown.
* **The session a request actually gets** -- the tenant's when a tenant is
  bound, the default one otherwise.

WHY ENGINES ARE CACHED AND BOUNDED
----------------------------------
Creating an engine per request would open a connection per request and defeat
the pool; that is why a cache exists.  But an unbounded cache keyed by tenant is
a leak the moment anything can influence the key -- and with ``asyncpg`` each
engine holds real sockets.  So the cache has a cap: past it the least recently
used engine is **disposed** before a new one is created.  A tenant used again
simply gets a fresh pool.  The cost of being wrong is a reconnect; the cost of
no cap is running out of file descriptors at the worst possible moment.

The cache API is async because disposal is: evicting an engine must actually
close its pool, not detach it and hope.  ``get_db`` is already async, so this
costs nothing at the call site.

WHY A LOCAL IMPORT
------------------
``src/config/database.py`` imports this module, so this module cannot import
``database`` at module scope without a cycle.  The default session factory is
therefore imported *inside* the function that needs it -- the same shape
``routes/chat.py`` already uses for ``get_db``.

WHAT THIS DOES NOT DO
---------------------
It does not decide *which* tenant a request is for; that is
``tenant_resolution``.  It does not create or drop databases; that is
``provisioning``.  Keeping the three apart is what lets the resolver and the
provisioner be tested without a Postgres, and this module's caching be tested
with SQLite.
"""

from __future__ import annotations

import os
import threading
from collections import OrderedDict

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.tenancy.tenant_resolution import current_tenant

#: Prefix for a tenant's database name.  Resolution never derives the name from
#: the slug -- the registry stores it -- but the provisioner builds it here, so
#: there is one definition rather than two that drift.
TENANT_DATABASE_PREFIX = "tenant_"

#: How many tenant engines may exist at once.  Sized for the connection budget,
#: not the customer count: each engine holds a pool of up to five sockets.
MAX_CACHED_ENGINES = 50

#: A **thread** lock, not ``asyncio.Lock``.  An ``asyncio.Lock`` created at
#: import time binds to the first event loop that awaits it, so a second loop in
#: the same process (a second ``TestClient``, a forked worker, an embedded
#: runner) raises "bound to a different event loop".  Nothing here needs to
#: await while holding the lock -- engine construction does no I/O, and disposal
#: happens after release -- so a thread lock is both correct and simpler.
_engine_lock = threading.Lock()
_engines: OrderedDict[str, tuple[AsyncEngine, async_sessionmaker[AsyncSession]]] = OrderedDict()


def database_name_for(slug: str) -> str:
    """Return the database name a freshly provisioned tenant should get."""
    return f"{TENANT_DATABASE_PREFIX}{slug}"


def database_url_for(control_url: str, database_name: str) -> str:
    """Return ``control_url`` with its database component replaced.

    Parsed rather than string-formatted: a password containing ``/`` or ``@``
    would make the formatted version point at a different host, and that failure
    is silent until it is a breach.  Query parameters are preserved so a
    deployment that needs ``sslmode`` keeps it.
    """
    url: URL = make_url(control_url)
    return url.set(database=database_name).render_as_string(hide_password=False)


def _build(database_name: str) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    """Build the engine and factory for one tenant database, uncached."""
    control_url = os.getenv("DATABASE_URL", "")
    if not control_url:
        raise RuntimeError("DATABASE_URL environment variable is not set")
    engine = create_async_engine(
        database_url_for(control_url, database_name),
        echo=False,
        pool_size=5,
        max_overflow=10,
        pool_pre_ping=True,
    )
    return engine, async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
    )


async def tenant_session_factory(database_name: str) -> async_sessionmaker[AsyncSession]:
    """Return the cached factory for ``database_name``, creating it if needed."""
    with _engine_lock:
        cached = _engines.get(database_name)
        if cached is not None:
            _engines.move_to_end(database_name)
            return cached[1]

        factory_pair = _build(database_name)
        _engines[database_name] = factory_pair

        evicted: list[AsyncEngine] = []
        while len(_engines) > MAX_CACHED_ENGINES:
            _, (old_engine, _old_factory) = _engines.popitem(last=False)
            evicted.append(old_engine)

    # Disposed outside the lock: closing a pool is I/O, and ``await`` inside a
    # ``threading.Lock`` would deadlock the whole worker.
    for engine in evicted:
        await engine.dispose()
    return factory_pair[1]


async def resolved_session_factory() -> async_sessionmaker[AsyncSession]:
    """Return the factory for the current request's tenant, or the default.

    No tenant bound (self-hosted, a background job, ``/health``) means the
    default database -- today's single-database behaviour, unchanged.
    """
    tenant = current_tenant.get()
    if tenant is None:
        from src.config.database import get_session_factory

        return get_session_factory()
    return await tenant_session_factory(tenant.database_name)


async def dispose_tenant_engines() -> None:
    """Dispose every cached tenant engine.  Called on application shutdown."""
    with _engine_lock:
        pairs = list(_engines.values())
        _engines.clear()
    for engine, _factory in pairs:
        await engine.dispose()


def cached_engine_count() -> int:
    """Return how many tenant engines are cached.  A test reads this."""
    with _engine_lock:
        return len(_engines)


async def clear_engine_cache() -> None:
    """Dispose and forget every cached engine.  Tests call this."""
    await dispose_tenant_engines()


__all__ = [
    "MAX_CACHED_ENGINES",
    "TENANT_DATABASE_PREFIX",
    "cached_engine_count",
    "clear_engine_cache",
    "database_name_for",
    "database_url_for",
    "dispose_tenant_engines",
    "resolved_session_factory",
    "tenant_session_factory",
]
