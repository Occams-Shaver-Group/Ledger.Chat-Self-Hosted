"""Tenant resolution (T6b): which customer is this request for?

WHAT THIS IS
------------
A pure host parser, a bounded directory lookup, a ``ContextVar``, and a pure
ASGI middleware that installs the result for the rest of the request.

THE ONE PROPERTY THAT MATTERS
-----------------------------
This decision selects **which database is read**.  A resolver that can be
confused is not a routing bug; it is one customer reading another's books. So
three rules, each with a test:

1. **The ``Host`` header, and nothing else.**  ``X-Forwarded-Host`` is
   client-supplied: trusting it lets an attacker name a victim's tenant and be
   served their database.  A reverse proxy must rewrite ``Host`` (nginx:
   ``proxy_set_header Host $host``), which is its default for a named
   ``server_name``.  Read ``Host`` only.

2. **Three outcomes, and two of them refuse.**  A host is either not a tenant
   host at all (apex, API host, or no base domain configured -- self-hosted),
   a well-formed tenant host, or a malformed tenant host.  Only the first falls
   back to the default database.  A host *under* the tenant base domain that is
   not exactly one label deep is refused rather than guessed: ``a.b.<base>``
   could be a misconfiguration or an attack, and both deserve a 404, not a
   silent read of the control database.

3. **Status is part of resolution.**  A tenant exists in the registry but is
   ``provisioning``, ``suspended`` or ``dropped`` is *not found*, not "fall back
   to default".  Falling back would serve the control database -- or another
   customer's -- to a request that named a real tenant.

WHY A SEPARATE ``TenantRecord``
-------------------------------
The middleware caches lookups, and an ORM instance detached from a closed
session is a trap (a lazy attribute raises ``DetachedInstanceError`` at the
worst moment).  A frozen dataclass holds exactly the three values resolution
needs, so the cache cannot outlive its usefulness into a broken object.

CACHING IS BOUNDED
------------------
One lookup per request per slug would make the registry table the hottest row
in the system.  A TTL cache fixes that and introduces the usual two hazards,
both handled: it is **capped** (an attacker spraying random hostnames must not
grow a dict without limit) and it caches **misses** too (so the same spray does
not become one query per request), both with the same short TTL.
"""

from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

#: Environment variable naming the domain tenant subdomains hang off, e.g.
#: ``tenants.ledger.chat``.  **Unset means self-hosted**: resolution returns
#: "not a tenant host" for every request and the application behaves exactly as
#: it did before T6b.  One switch, one meaning.
BASE_DOMAIN_ENV = "TENANT_BASE_DOMAIN"

#: How long a directory answer is reused.  Short: a suspended tenant must stop
#: resolving promptly, and a new tenant must start resolving promptly.
CACHE_TTL_SECONDS = 30.0

#: How many slug answers are kept.  A hostile client can name unlimited hosts.
MAX_CACHED_LOOKUPS = 512

#: The endpoints a **hosted** deployment may serve from the control database.
#:
#: This is the second half of fail-closed, and the easy half to miss.  The
#: resolver refuses an unknown *tenant host*, but a request to the apex
#: (``api.ledger.chat``) is "not a tenant host" and would otherwise fall back to
#: the control database -- so every business route would be reachable there,
#: reading and writing the control plane.  In hosted mode the control database
#: therefore serves a short, enumerated list of paths and nothing else.
#:
#: Exact matches, not prefixes: a prefix rule would admit ``/docsomething``,
#: and an enumerated set is auditable in one line.
CONTROL_PATHS: frozenset[str] = frozenset(
    {
        "/health",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
    }
)

#: A tenant slug is a DNS label and also becomes part of a database name, so it
#: is validated once, here, for both.  Letters, digits and underscore; starts
#: with a letter; long enough to be meaningful.  No hyphen: a hyphenated
#: database identifier needs quoting everywhere it is used, and the quoting is
#: what gets forgotten.
_SLUG_LENGTH = 63


class TenantNotFound(LookupError):
    """A request named a tenant that does not resolve to a database."""


@dataclass(frozen=True)
class TenantRecord:
    """The three values resolution needs, detached from any session."""

    slug: str
    database_name: str
    status: str


@dataclass(frozen=True)
class TenantHost:
    """A well-formed tenant host: exactly one label under the base domain."""

    slug: str


@dataclass(frozen=True)
class NotTenantHost:
    """Not a tenant host: apex, API host, or no base domain configured."""


@dataclass(frozen=True)
class MalformedTenantHost:
    """A host under the base domain that is not one clean label.  Refused."""

    detail: str


HostVerdict = TenantHost | NotTenantHost | MalformedTenantHost

current_tenant: ContextVar[TenantRecord | None] = ContextVar(
    "current_tenant", default=None
)


@contextmanager
def tenant_scope(tenant: TenantRecord | None) -> Iterator[None]:
    """Run the block with ``tenant`` bound, then restore.  Token-based."""
    token = current_tenant.set(tenant)
    try:
        yield
    finally:
        current_tenant.reset(token)


def base_domain() -> str | None:
    """Return the configured tenant base domain, lowercased, or ``None``."""
    value = (os.getenv(BASE_DOMAIN_ENV) or "").strip().lower().rstrip(".")
    return value or None


def validate_slug(slug: str) -> str:
    """Return ``slug`` unchanged, or raise ``ValueError`` naming the problem.

    Lowercase only, and the check is written out rather than expressed with
    ``isalpha``/``isalnum``: those accept uppercase and non-ASCII letters, and
    an uppercase slug would produce ``tenant_Acme`` next to ``tenant_acme``.
    DNS is case-insensitive, so those must be one tenant, not two databases.
    """
    if not slug:
        raise ValueError("tenant slug is empty")
    if len(slug) > _SLUG_LENGTH:
        raise ValueError(f"tenant slug is longer than {_SLUG_LENGTH} characters")
    if not ("a" <= slug[0] <= "z"):
        raise ValueError("tenant slug must start with a lowercase ASCII letter")
    if not all(("a" <= char <= "z") or ("0" <= char <= "9") or char == "_" for char in slug):
        raise ValueError(
            "tenant slug may contain only lowercase letters, digits and underscores"
        )
    return slug


def strip_port(host: str) -> str:
    """Return ``host`` without a port, handling IPv6 literals.

    ``acme.tenants.example.com:8000`` -> ``acme.tenants.example.com``.
    ``[::1]:8000`` -> ``::1``.  An unbracketed value with several colons is an
    IPv6 literal without a port, not a host with a port.
    """
    host = host.strip().lower()
    if host.startswith("["):
        closing = host.find("]")
        if closing != -1:
            return host[1:closing]
        return host
    if host.count(":") == 1:
        return host.split(":", 1)[0]
    return host


def parse_host(host: str, base: str | None) -> HostVerdict:
    """Classify a ``Host`` header against the tenant base domain.

    Order is deliberate: the base-domain check runs first, so a self-hosted
    install (no base domain) returns ``NotTenantHost`` and never reaches the
    slug validation that could refuse a request it used to serve.
    """
    if base is None:
        return NotTenantHost()

    host = strip_port(host).rstrip(".")
    if not host:
        return NotTenantHost()
    if host == base:
        return NotTenantHost()

    suffix = "." + base
    if not host.endswith(suffix):
        return NotTenantHost()

    label = host[: -len(suffix)]
    if not label:
        return NotTenantHost()
    if "." in label:
        return MalformedTenantHost(
            "host has more than one label below the tenant base domain"
        )
    try:
        return TenantHost(slug=validate_slug(label))
    except ValueError as exc:
        return MalformedTenantHost(str(exc))


class TenantDirectory(Protocol):
    """Where a slug becomes a database name.  Implemented by the registry."""

    async def lookup(self, slug: str) -> TenantRecord | None:
        """Return the active tenant for ``slug``, or ``None``."""
        ...


class SqlTenantDirectory:
    """The registry, read from the control database.

    Deliberately uses ``get_session_factory()`` directly rather than ``get_db``:
    ``get_db`` asks this module which tenant a request is for, so going through
    it would be a cycle -- and the control database is by definition the one
    that is not a tenant's.
    """

    async def lookup(self, slug: str) -> TenantRecord | None:
        from sqlalchemy import select

        from src.config.database import get_session_factory
        from src.models.tenant import ACTIVE_STATUS, Tenant

        async with get_session_factory()() as session:
            result = await session.execute(
                select(Tenant).where(
                    Tenant.slug == slug, Tenant.status == ACTIVE_STATUS
                )
            )
            tenant = result.scalar_one_or_none()
            if tenant is None:
                return None
            return TenantRecord(
                slug=tenant.slug,
                database_name=tenant.database_name,
                status=tenant.status,
            )


class TenantCache:
    """A bounded, expiring cache over a :class:`TenantDirectory`."""

    def __init__(
        self,
        directory: TenantDirectory,
        *,
        ttl: float = CACHE_TTL_SECONDS,
        max_entries: int = MAX_CACHED_LOOKUPS,
    ) -> None:
        self._directory = directory
        self._ttl = ttl
        self._max_entries = max_entries
        self._entries: OrderedDict[str, tuple[TenantRecord | None, float]] = OrderedDict()

    async def lookup(self, slug: str) -> TenantRecord | None:
        now = time.monotonic()
        cached = self._entries.get(slug)
        if cached is not None:
            record, expires_at = cached
            if expires_at > now:
                self._entries.move_to_end(slug)
                return record
            del self._entries[slug]

        record = await self._directory.lookup(slug)
        self._entries[slug] = (record, now + self._ttl)
        self._entries.move_to_end(slug)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)
        return record

    def invalidate(self, slug: str | None = None) -> None:
        """Forget one slug, or everything.  Called when the registry changes."""
        if slug is None:
            self._entries.clear()
        else:
            self._entries.pop(slug, None)


_directory: TenantDirectory | None = None
_cache: TenantCache | None = None


def set_directory(directory: TenantDirectory | None) -> None:
    """Install the directory used by the middleware.  Tests call this."""
    global _directory, _cache
    _directory = directory
    _cache = TenantCache(directory) if directory is not None else None


def get_cache() -> TenantCache | None:
    """Return the installed cache, if any.  Tests read this."""
    return _cache


async def resolve(host: str, *, directory: TenantDirectory | None = None) -> TenantRecord | None:
    """Resolve a ``Host`` header to an active tenant, or raise/return ``None``.

    ``None`` means "not a tenant host": serve the default database.  Raises
    :class:`TenantNotFound` for a malformed tenant host, or for a well-formed
    one whose slug is unknown or not active.  Both refusals are the same
    exception with different messages so a caller cannot accidentally treat
    one as "carry on".

    Note what is *not* raised: a lookup failure (the registry being down) is not
    caught here.  A database outage must be a 500, never a fallback to the
    control database.
    """
    verdict = parse_host(host, base_domain())
    if isinstance(verdict, NotTenantHost):
        return None
    if isinstance(verdict, MalformedTenantHost):
        raise TenantNotFound(verdict.detail)

    if directory is not None:
        record = await directory.lookup(verdict.slug)
    else:
        if _cache is None:
            set_directory(SqlTenantDirectory())
        assert _cache is not None
        record = await _cache.lookup(verdict.slug)

    if record is None:
        raise TenantNotFound(f"unknown tenant {verdict.slug!r}")
    return record


def _header(scope: Mapping[str, Any], name: bytes) -> str | None:
    """Return the first value of header ``name`` from an ASGI scope."""
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value.decode("latin-1")
    return None


async def _refuse_http(send: Any, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 404,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class TenantResolutionMiddleware:
    """Bind the request's tenant for the rest of the request.

    **Pure ASGI, not ``BaseHTTPMiddleware``.**  The binding is a
    ``ContextVar``, and ``BaseHTTPMiddleware`` runs the downstream app in a
    separate task; a context change made there is far subtler to reason about
    than one made in the same coroutine, and this is not a place to be subtle.
    A pure middleware runs in the same task and unwinds with ``with``.

    The refusal detail is deliberately generic: naming the tenant would tell an
    unauthenticated caller which customers exist.
    """

    #: What every refusal says.  Constant so that unknown, suspended and
    #: dropped tenants are indistinguishable from outside.
    REFUSAL = "Unknown tenant"

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        host = _header(scope, b"host") or ""
        try:
            tenant = await resolve(host)
        except TenantNotFound:
            await self._refuse(scope, send)
            return

        with tenant_scope(tenant):
            # The second half of fail-closed, inline rather than a second
            # middleware.  A separate guard reads what this one sets, so its
            # correctness would depend on registration order in ``index.py`` --
            # and the wrong order fails *open*, serving the control database to
            # every route.  One class, one registration, no order to get wrong.
            if self._control_plane_refused(scope, tenant):
                await self._refuse(scope, send)
                return
            await self.app(scope, receive, send)

    def _control_plane_refused(self, scope: Any, tenant: TenantRecord | None) -> bool:
        """True when a hosted deployment is about to use the control database.

        Inactive for a self-hosted install (no base domain), which has no
        control plane distinct from its data.  In hosted mode only
        :data:`CONTROL_PATHS` may run without a tenant: the apex host must not
        be a side door into the registry and every other control table.
        """
        if base_domain() is None or tenant is not None:
            return False
        return scope.get("path", "") not in CONTROL_PATHS

    async def _refuse(self, scope: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4404})
        else:
            await _refuse_http(send, self.REFUSAL)


__all__ = [
    "BASE_DOMAIN_ENV",
    "CACHE_TTL_SECONDS",
    "CONTROL_PATHS",
    "MAX_CACHED_LOOKUPS",
    "HostVerdict",
    "MalformedTenantHost",
    "NotTenantHost",
    "SqlTenantDirectory",
    "TenantCache",
    "TenantDirectory",
    "TenantHost",
    "TenantNotFound",
    "TenantRecord",
    "TenantResolutionMiddleware",
    "base_domain",
    "current_tenant",
    "get_cache",
    "parse_host",
    "resolve",
    "set_directory",
    "strip_port",
    "tenant_scope",
    "validate_slug",
]
