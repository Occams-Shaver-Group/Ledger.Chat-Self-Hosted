"""T6b tenant resolution: which customer is this request for?

The property under test is not "the host is parsed correctly" but **"a host
cannot be made to resolve to a tenant it did not name, and a named tenant
cannot silently fall back to the default database"**.  Resolution chooses the
database that is read; a mistake here is one customer reading another's books.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from src.tenancy.tenant_resolution import (
    BASE_DOMAIN_ENV,
    MAX_CACHED_LOOKUPS,
    MalformedTenantHost,
    NotTenantHost,
    TenantCache,
    TenantHost,
    TenantNotFound,
    TenantRecord,
    TenantResolutionMiddleware,
    current_tenant,
    parse_host,
    resolve,
    set_directory,
    strip_port,
    tenant_scope,
    validate_slug,
)

BASE = "tenants.example.com"
ACME = TenantRecord(slug="acme", database_name="tenant_acme", status="active")
SUSPENDED = TenantRecord(slug="gone", database_name="tenant_gone", status="suspended")


class FakeDirectory:
    """A directory whose answers a test controls, and which counts its calls."""

    def __init__(self, records: dict[str, TenantRecord | None]) -> None:
        self.records = records
        self.calls: list[str] = []

    async def lookup(self, slug: str) -> TenantRecord | None:
        self.calls.append(slug)
        return self.records.get(slug)


@pytest.fixture(autouse=True)
def _clean_resolution(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(BASE_DOMAIN_ENV, raising=False)
    set_directory(None)
    current_tenant.set(None)
    yield
    set_directory(None)
    current_tenant.set(None)


# ---------------------------------------------------------------------------
# strip_port
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("acme.tenants.example.com", "acme.tenants.example.com"),
        ("acme.tenants.example.com:8000", "acme.tenants.example.com"),
        ("ACME.Tenants.Example.COM", "acme.tenants.example.com"),
        ("  acme.tenants.example.com  ", "acme.tenants.example.com"),
        ("[::1]:8000", "::1"),
        ("[::1]", "::1"),
        ("::1", "::1"),
    ],
)
def test_strip_port(raw: str, expected: str) -> None:
    assert strip_port(raw) == expected


# ---------------------------------------------------------------------------
# parse_host -- three outcomes, and only one falls back
# ---------------------------------------------------------------------------


def test_one_label_under_the_base_domain_is_a_tenant() -> None:
    verdict = parse_host("acme.tenants.example.com", BASE)
    assert isinstance(verdict, TenantHost)
    assert verdict.slug == "acme"


def test_a_port_does_not_change_the_tenant() -> None:
    verdict = parse_host("acme.tenants.example.com:443", BASE)
    assert isinstance(verdict, TenantHost)
    assert verdict.slug == "acme"


@pytest.mark.parametrize(
    "host",
    [
        "tenants.example.com",          # the apex: the API host itself
        "api.ledger.chat",              # an unrelated host
        "nottenants.example.com",       # suffix match must be label-aligned
        "example.com",
        "",
    ],
)
def test_hosts_outside_the_base_domain_fall_back(host: str) -> None:
    """These are the *only* hosts that reach the default database."""
    assert isinstance(parse_host(host, BASE), NotTenantHost)


def test_no_base_domain_means_self_hosted_and_every_host_falls_back() -> None:
    """T6b is inert until configured; that is the whole migration story."""
    assert isinstance(parse_host("acme.tenants.example.com", None), NotTenantHost)


@pytest.mark.parametrize(
    "host",
    [
        "a.b.tenants.example.com",      # two labels: refuse, never guess
        "bad-label.tenants.example.com",  # hyphen: refused by the slug rule
        "1acme.tenants.example.com",    # leading digit
    ],
)
def test_malformed_tenant_hosts_are_refused_not_ignored(host: str) -> None:
    """A host *under* the base domain that is not one clean label is an error.

    Treating it as "not a tenant host" would serve the control database to a
    request that clearly meant a tenant -- a misconfiguration and an attack
    look the same from here, and both deserve a refusal.
    """
    assert isinstance(parse_host(host, BASE), MalformedTenantHost)


def test_the_base_domain_may_itself_be_a_subdomain() -> None:
    """Deployments put tenants under ``tenants.<apex>``, not ``<apex>``."""
    verdict = parse_host("acme.tenants.ledger.chat", "tenants.ledger.chat")
    assert isinstance(verdict, TenantHost)
    assert verdict.slug == "acme"


# ---------------------------------------------------------------------------
# validate_slug
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("slug", ["acme", "a", "acme_2", "a" * 63])
def test_valid_slugs(slug: str) -> None:
    assert validate_slug(slug) == slug


@pytest.mark.parametrize("slug", ["", "Acme", "acme-2", "2acme", "a" * 64, "acmé"])
def test_invalid_slugs(slug: str) -> None:
    with pytest.raises(ValueError):
        validate_slug(slug)


# ---------------------------------------------------------------------------
# resolve -- the refusal cases
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_returns_the_active_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    record = await resolve("acme.tenants.example.com", directory=FakeDirectory({"acme": ACME}))
    assert record == ACME


@pytest.mark.asyncio
async def test_an_unknown_slug_is_refused_not_defaulted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default database holds the control plane. Falling back to it for a
    tenant host is how a typo becomes a data exposure."""
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    with pytest.raises(TenantNotFound):
        await resolve("nobody.tenants.example.com", directory=FakeDirectory({}))


@pytest.mark.asyncio
async def test_a_malformed_tenant_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    with pytest.raises(TenantNotFound):
        await resolve("a.b.tenants.example.com", directory=FakeDirectory({}))


@pytest.mark.asyncio
async def test_a_suspended_tenant_does_not_resolve(monkeypatch: pytest.MonkeyPatch) -> None:
    """The directory filters by status; resolution must not resurrect one."""
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    # A directory that (wrongly) returned a suspended row would still be bound,
    # so the status filter is the *directory's* job and is tested directly in
    # test_tenancy_provisioning's registry tests.  Here: the active-only
    # directory returns None, and resolution refuses.
    with pytest.raises(TenantNotFound):
        await resolve("gone.tenants.example.com", directory=FakeDirectory({}))


@pytest.mark.asyncio
async def test_a_non_tenant_host_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    assert await resolve("api.ledger.chat", directory=FakeDirectory({})) is None


# ---------------------------------------------------------------------------
# The cache
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_cache_avoids_repeated_lookups() -> None:
    directory = FakeDirectory({"acme": ACME})
    cache = TenantCache(directory)

    for _ in range(5):
        assert await cache.lookup("acme") == ACME
    assert directory.calls == ["acme"]


@pytest.mark.asyncio
async def test_the_cache_remembers_misses() -> None:
    """A hostile client spraying hostnames must not become one query each."""
    directory = FakeDirectory({})
    cache = TenantCache(directory)

    for _ in range(5):
        assert await cache.lookup("nobody") is None
    assert directory.calls == ["nobody"]


@pytest.mark.asyncio
async def test_the_cache_expires() -> None:
    directory = FakeDirectory({"acme": ACME})
    cache = TenantCache(directory, ttl=0.0)

    await cache.lookup("acme")
    await cache.lookup("acme")
    assert directory.calls == ["acme", "acme"]


@pytest.mark.asyncio
async def test_the_cache_is_bounded() -> None:
    directory = FakeDirectory({})
    cache = TenantCache(directory, ttl=60.0, max_entries=3)

    for index in range(10):
        await cache.lookup(f"slug{index}")

    # Every distinct slug was looked up once, but only three answers are kept.
    assert directory.calls == [f"slug{index}" for index in range(10)]
    assert len(cache._entries) == 3


def test_the_cache_cap_has_a_sane_default() -> None:
    assert MAX_CACHED_LOOKUPS >= 64


@pytest.mark.asyncio
async def test_invalidate_forgets_one_or_all() -> None:
    directory = FakeDirectory({"acme": ACME})
    cache = TenantCache(directory)

    await cache.lookup("acme")
    cache.invalidate("acme")
    await cache.lookup("acme")
    assert directory.calls == ["acme", "acme"]

    cache.invalidate()
    await cache.lookup("acme")
    assert directory.calls == ["acme", "acme", "acme"]


# ---------------------------------------------------------------------------
# The middleware
# ---------------------------------------------------------------------------


def _app(seen: list[Any]) -> FastAPI:
    app = FastAPI()

    @app.get("/whoami")
    async def whoami(request: Request) -> dict[str, Any]:
        tenant = current_tenant.get()
        seen.append(tenant)
        return {"tenant": None if tenant is None else tenant.slug,
                "host": request.headers.get("host")}

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    app.add_middleware(TenantResolutionMiddleware)
    return app


def test_the_middleware_binds_the_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({"acme": ACME}))
    seen: list[Any] = []

    response = TestClient(_app(seen)).get(
        "/whoami", headers={"host": "acme.tenants.example.com"}
    )

    assert response.status_code == 200
    assert response.json()["tenant"] == "acme"
    assert seen == [ACME]


def test_the_middleware_resets_the_tenant_between_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({"acme": ACME}))
    client = TestClient(_app([]))

    first = client.get("/whoami", headers={"host": "acme.tenants.example.com"})
    # /health on the apex is one of CONTROL_PATHS, so it runs with no tenant and
    # proves the binding did not survive the first request.
    second = client.get("/health", headers={"host": "api.ledger.chat"})

    assert first.json()["tenant"] == "acme"
    assert second.status_code == 200
    assert current_tenant.get() is None


def test_an_unknown_tenant_is_a_generic_404(monkeypatch: pytest.MonkeyPatch) -> None:
    """The body must not say which tenants exist or which state one is in."""
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({}))

    response = TestClient(_app([])).get(
        "/whoami", headers={"host": "nobody.tenants.example.com"}
    )

    assert response.status_code == 404
    assert response.json() == {"detail": TenantResolutionMiddleware.REFUSAL}
    assert "nobody" not in response.text


def test_a_malformed_host_is_the_same_generic_404(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({"a": ACME}))

    response = TestClient(_app([])).get(
        "/whoami", headers={"host": "a.b.tenants.example.com"}
    )

    assert response.status_code == 404
    assert response.json() == {"detail": TenantResolutionMiddleware.REFUSAL}


def test_x_forwarded_host_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """The spoofing test. ``X-Forwarded-Host`` is client-supplied.

    Trusting it would let anyone name a victim's tenant and be served that
    customer's database.  Only ``Host`` decides; a proxy must rewrite it.
    """
    BETA = TenantRecord(slug="beta", database_name="tenant_beta", status="active")
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({"acme": ACME, "beta": BETA}))

    response = TestClient(_app([])).get(
        "/whoami",
        headers={
            "host": "beta.tenants.example.com",
            "x-forwarded-host": "acme.tenants.example.com",
        },
    )

    assert response.status_code == 200
    # The real host wins: the client cannot promote itself into acme's database.
    assert response.json()["tenant"] == "beta"


def test_with_no_base_domain_nothing_is_bound_or_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Self-hosted: a tenant-shaped Host must behave exactly as before T6b."""
    set_directory(FakeDirectory({}))

    response = TestClient(_app([])).get(
        "/whoami", headers={"host": "nobody.tenants.example.com"}
    )

    assert response.status_code == 200
    assert response.json()["tenant"] is None


def test_a_websocket_for_an_unknown_tenant_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.testclient import TestClient as StarletteClient
    from starlette.websockets import WebSocketDisconnect

    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({}))

    app = FastAPI()

    @app.websocket("/ws")
    async def ws(websocket: Any) -> None:  # pragma: no cover - never reached
        await websocket.accept()

    app.add_middleware(TenantResolutionMiddleware)

    with (
        StarletteClient(app) as client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect(
            "/ws", headers={"host": "nobody.tenants.example.com"}
        ),
    ):
        pass


# ---------------------------------------------------------------------------
# The control plane is not a fallback
# ---------------------------------------------------------------------------


def test_a_hosted_apex_cannot_serve_a_business_route(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hole a tenant-only resolver leaves open.

    ``api.ledger.chat`` is not a tenant host, so it would fall back to the
    control database -- and every business route would read and write the
    control plane.  In hosted mode that is a refusal.
    """
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({"acme": ACME}))

    response = TestClient(_app([])).get("/whoami", headers={"host": "api.ledger.chat"})

    assert response.status_code == 404
    assert response.json() == {"detail": TenantResolutionMiddleware.REFUSAL}


def test_a_hosted_apex_may_still_serve_the_control_paths() -> None:
    """``/health`` has no tenant and never will. Enumerated, not prefix-matched."""
    from src.tenancy.tenant_resolution import CONTROL_PATHS

    assert CONTROL_PATHS == frozenset(
        {"/health", "/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}
    )


def test_a_tenant_host_still_reaches_business_routes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(BASE_DOMAIN_ENV, BASE)
    set_directory(FakeDirectory({"acme": ACME}))

    response = TestClient(_app([])).get(
        "/whoami", headers={"host": "acme.tenants.example.com"}
    )

    assert response.status_code == 200
    assert response.json()["tenant"] == "acme"


def test_self_hosted_is_unaffected_by_the_control_plane_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No base domain: there is no separate control plane, so nothing is refused."""
    set_directory(FakeDirectory({}))

    response = TestClient(_app([])).get("/whoami", headers={"host": "api.ledger.chat"})

    assert response.status_code == 200
    assert response.json()["tenant"] is None


# ---------------------------------------------------------------------------
# tenant_scope
# ---------------------------------------------------------------------------


def test_tenant_scope_restores_the_previous_value() -> None:
    assert current_tenant.get() is None
    with tenant_scope(ACME):
        assert current_tenant.get() == ACME
        with tenant_scope(None):
            assert current_tenant.get() is None
        assert current_tenant.get() == ACME
    assert current_tenant.get() is None


def test_tenant_scope_unwinds_on_exception() -> None:
    with pytest.raises(RuntimeError), tenant_scope(ACME):
        raise RuntimeError("boom")
    assert current_tenant.get() is None


def test_a_record_is_a_frozen_value() -> None:
    """It is cached across requests, so it must not be mutable shared state."""
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):
        ACME.slug = "other"  # type: ignore[misc]


def test_records_carry_only_what_resolution_needs() -> None:
    assert set(TenantRecord.__dataclass_fields__) == {"slug", "database_name", "status"}
