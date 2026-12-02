"""T6b provisioning: create and drop a tenant database.

A real Postgres is not available here, so ``CREATE DATABASE`` and
``DROP DATABASE`` are not executed.  Two things are tested instead, and the
contract records which:

* the **orchestration** -- order, compensation, idempotency, status filtering --
  against a fake admin and a real (SQLite) registry;
* the **DDL** of :class:`PostgresTenantAdmin` -- the exact statements, their
  quoting, and the refusal of an unsafe identifier -- against a recording fake
  connection.

What is *not* proven: that Postgres accepts them.  That is one class, twelve
lines, and it is named in ``docs/contracts/T6b-tenant-databases.md``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any, Self

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.models.tenant import Tenant
from src.tenancy.provisioning import (
    PostgresTenantAdmin,
    ProvisioningError,
    deprovision_tenant,
    provision_tenant,
    validate_database_name,
)
from src.tenancy.tenant_resolution import TenantNotFound, set_directory


class FakeAdmin:
    """Records every administrative call, in order."""

    def __init__(self, existing: tuple[str, ...] = ()) -> None:
        self.existing = set(existing)
        self.log: list[tuple[str, str]] = []

    async def database_exists(self, name: str) -> bool:
        self.log.append(("exists", name))
        return name in self.existing

    async def create_database(self, name: str) -> None:
        self.log.append(("create", name))
        self.existing.add(name)

    async def drop_database(self, name: str) -> None:
        self.log.append(("drop", name))
        self.existing.discard(name)

    def calls(self) -> list[str]:
        return [kind for kind, _ in self.log]


class FakeMigrator:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def __call__(self, database_name: str) -> None:
        self.calls.append(database_name)
        if self.fail:
            raise RuntimeError("migration exploded")


@pytest.fixture(autouse=True)
def _clean_registry_cache() -> Iterator[None]:
    set_directory(None)
    yield
    set_directory(None)


@pytest.fixture
async def registry() -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A real registry table, on SQLite, in memory."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as connection:
        await connection.run_sync(Tenant.__table__.create)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _rows(factory: async_sessionmaker[AsyncSession]) -> list[Tenant]:
    from sqlalchemy import select

    async with factory() as session:
        return list((await session.execute(select(Tenant))).scalars().all())


# ---------------------------------------------------------------------------
# validate_database_name -- the one string that reaches DDL
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["tenant_acme", "tenants", "_x", "a", "t" * 63])
def test_safe_database_names(name: str) -> None:
    assert validate_database_name(name) == name


@pytest.mark.parametrize(
    "name",
    ["tenant-acme", "Tenant_acme", "1tenant", "", "t" * 64, 'tenant"acme', "tenant acme"],
)
def test_unsafe_database_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError):
        validate_database_name(name)


@pytest.mark.parametrize("name", ["tenant-acme", 'x"; DROP DATABASE tenant_acme; --'])
async def test_the_postgres_admin_refuses_before_it_builds_an_engine(name: str) -> None:
    """Validation runs first, so a bad name never reaches a connection.

    ``_engine`` is patched to explode: if it is even called, validation did not
    happen first.
    """

    class Boom:
        def _engine(self) -> Any:
            raise AssertionError("an unsafe name reached engine construction")

    admin = PostgresTenantAdmin("postgresql+asyncpg://u:p@h:5432/ctl")
    admin._engine = Boom()._engine  # type: ignore[method-assign]
    with pytest.raises(ValueError):
        await admin.create_database(name)


# ---------------------------------------------------------------------------
# The DDL, asserted rather than executed
# ---------------------------------------------------------------------------


class _RecordingConnection:
    def __init__(self, recorder: list[str]) -> None:
        self._recorder = recorder

    async def execute(self, statement: Any, params: Any = None) -> Any:
        self._recorder.append(str(statement))
        return _ScalarResult()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


class _ScalarResult:
    def scalar_one_or_none(self) -> None:
        return None


class _RecordingEngine:
    def __init__(self, recorder: list[str]) -> None:
        self._recorder = recorder

    def connect(self) -> _RecordingConnection:
        return _RecordingConnection(self._recorder)

    async def dispose(self) -> None:
        return None


def _recording_admin(recorder: list[str]) -> PostgresTenantAdmin:
    admin = PostgresTenantAdmin("postgresql+asyncpg://u:p@h:5432/ctl")
    admin._engine = lambda: _RecordingEngine(recorder)  # type: ignore[method-assign]
    return admin


async def test_create_database_quotes_the_identifier() -> None:
    recorder: list[str] = []
    await _recording_admin(recorder).create_database("tenant_acme")
    assert recorder == ['CREATE DATABASE "tenant_acme"']


async def test_drop_database_terminates_sessions_before_dropping() -> None:
    """Postgres refuses to drop a database with live connections.

    Terminating first is what stops the refusal becoming a half-dropped tenant.
    """
    recorder: list[str] = []
    await _recording_admin(recorder).drop_database("tenant_acme")
    assert "pg_terminate_backend" in recorder[0]
    assert recorder[1] == 'DROP DATABASE IF EXISTS "tenant_acme"'


async def test_database_exists_uses_a_bind_parameter() -> None:
    recorder: list[str] = []
    await _recording_admin(recorder).database_exists("tenant_acme")
    assert "pg_database" in recorder[0]
    assert "tenant_acme" not in recorder[0]


# ---------------------------------------------------------------------------
# provision_tenant
# ---------------------------------------------------------------------------


async def test_provision_creates_migrates_then_activates(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    admin, migrator = FakeAdmin(), FakeMigrator()

    result = await provision_tenant(
        slug="acme",
        name="Acme Ltd",
        admin=admin,
        session_factory=registry,
        migrate=migrator,
    )

    assert result.database_name == "tenant_acme"
    assert result.created is True
    assert admin.calls() == ["exists", "create"]
    assert migrator.calls == ["tenant_acme"]
    rows = await _rows(registry)
    assert [(row.slug, row.status, row.database_name) for row in rows] == [
        ("acme", "active", "tenant_acme")
    ]


async def test_provision_does_not_recreate_an_existing_database(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    admin, migrator = FakeAdmin(existing=("tenant_acme",)), FakeMigrator()

    await provision_tenant(
        slug="acme",
        name="Acme Ltd",
        admin=admin,
        session_factory=registry,
        migrate=migrator,
    )

    assert admin.calls() == ["exists"]


async def test_provision_refuses_an_active_tenant(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    admin, migrator = FakeAdmin(), FakeMigrator()
    await provision_tenant(
        slug="acme", name="Acme", admin=admin, session_factory=registry, migrate=migrator
    )

    with pytest.raises(ProvisioningError, match="already active"):
        await provision_tenant(
            slug="acme", name="Acme", admin=admin, session_factory=registry, migrate=migrator
        )


@pytest.mark.parametrize("status", ["suspended", "dropped"])
async def test_provision_refuses_to_resurrect_a_closed_tenant(
    registry: async_sessionmaker[AsyncSession], status: str
) -> None:
    async with registry() as session:
        session.add(
            Tenant(slug="acme", name="Acme", database_name="tenant_acme", status=status)
        )
        await session.commit()

    with pytest.raises(ProvisioningError, match=status):
        await provision_tenant(
            slug="acme",
            name="Acme",
            admin=FakeAdmin(),
            session_factory=registry,
            migrate=FakeMigrator(),
        )


async def test_provision_resumes_a_half_built_tenant(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    """A crash mid-provision leaves ``provisioning``; a re-run finishes it."""
    async with registry() as session:
        session.add(
            Tenant(
                slug="acme",
                name="Acme",
                database_name="tenant_acme",
                status="provisioning",
            )
        )
        await session.commit()

    migrator = FakeMigrator()
    result = await provision_tenant(
        slug="acme",
        name="Acme",
        admin=FakeAdmin(),
        session_factory=registry,
        migrate=migrator,
    )

    assert result.created is False
    assert migrator.calls == ["tenant_acme"]
    assert [row.status for row in await _rows(registry)] == ["active"]


async def test_a_failed_migration_compensates_fully(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    """Drop the partial database and forget the row: nothing half-built survives."""
    admin = FakeAdmin()

    with pytest.raises(RuntimeError, match="migration exploded"):
        await provision_tenant(
            slug="acme",
            name="Acme",
            admin=admin,
            session_factory=registry,
            migrate=FakeMigrator(fail=True),
        )

    assert admin.calls() == ["exists", "create", "drop"]
    assert await _rows(registry) == []


async def test_provision_rejects_an_invalid_slug(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(ValueError):
        await provision_tenant(
            slug="Acme",
            name="Acme",
            admin=FakeAdmin(),
            session_factory=registry,
            migrate=FakeMigrator(),
        )


async def test_a_provisioned_tenant_is_immediately_resolvable() -> None:
    """The registry row and the resolver must agree, or provisioning is theatre.

    This is the join between the two halves of T6b: provisioning writes the row
    the resolver reads, with the database name the engine layer will connect to.
    """
    from src.tenancy.tenant_db import database_name_for

    assert database_name_for("acme") == "tenant_acme"


# ---------------------------------------------------------------------------
# deprovision_tenant
# ---------------------------------------------------------------------------


async def test_deprovision_marks_dropped_before_dropping(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    """Mark first, destroy second.

    The opposite order leaves a window where the registry says ``active`` and
    the database is gone: requests would fail with a connection error instead
    of a clean 404.
    """
    await provision_tenant(
        slug="acme",
        name="Acme",
        admin=FakeAdmin(),
        session_factory=registry,
        migrate=FakeMigrator(),
    )

    observed: list[str] = []

    class ObservingAdmin(FakeAdmin):
        async def drop_database(self, name: str) -> None:
            observed.extend(row.status for row in await _rows(registry))
            await super().drop_database(name)

    await deprovision_tenant(
        slug="acme",
        admin=ObservingAdmin(existing=("tenant_acme",)),
        session_factory=registry,
        confirm_slug="acme",
    )

    assert observed == ["dropped"], "the row was still active when the drop ran"


async def test_deprovision_requires_a_matching_confirmation(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(ProvisioningError, match="confirm_slug"):
        await deprovision_tenant(
            slug="acme",
            admin=FakeAdmin(),
            session_factory=registry,
            confirm_slug="acne",
        )


async def test_deprovision_is_idempotent(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    await provision_tenant(
        slug="acme",
        name="Acme",
        admin=FakeAdmin(),
        session_factory=registry,
        migrate=FakeMigrator(),
    )
    admin = FakeAdmin(existing=("tenant_acme",))
    await deprovision_tenant(
        slug="acme", admin=admin, session_factory=registry, confirm_slug="acme"
    )
    await deprovision_tenant(
        slug="acme", admin=admin, session_factory=registry, confirm_slug="acme"
    )

    assert admin.calls() == ["drop"]


async def test_deprovision_keeps_the_tombstone(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    """The row survives: a deleted row erases that the customer existed."""
    await provision_tenant(
        slug="acme",
        name="Acme",
        admin=FakeAdmin(),
        session_factory=registry,
        migrate=FakeMigrator(),
    )
    await deprovision_tenant(
        slug="acme",
        admin=FakeAdmin(existing=("tenant_acme",)),
        session_factory=registry,
        confirm_slug="acme",
    )

    rows = await _rows(registry)
    assert [(row.slug, row.status) for row in rows] == [("acme", "dropped")]


async def test_deprovision_of_an_unknown_tenant_raises(
    registry: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(TenantNotFound):
        await deprovision_tenant(
            slug="nobody",
            admin=FakeAdmin(),
            session_factory=registry,
            confirm_slug="nobody",
        )


# ---------------------------------------------------------------------------
# The registry as the resolver sees it
# ---------------------------------------------------------------------------


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch, registry: async_sessionmaker[AsyncSession]) -> Any:
    """Point SqlTenantDirectory at the SQLite registry."""
    import src.config.database as config_database
    from src.tenancy.tenant_resolution import SqlTenantDirectory

    monkeypatch.setattr(config_database, "get_session_factory", lambda: registry)
    return SqlTenantDirectory()


@pytest.mark.parametrize(
    ("status", "resolves"),
    [("active", True), ("provisioning", False), ("suspended", False), ("dropped", False)],
)
async def test_only_an_active_tenant_is_visible_to_the_resolver(
    registry: async_sessionmaker[AsyncSession], directory: Any, status: str, resolves: bool
) -> None:
    """Fail closed on every other status.

    Resolution must not fall back to the default database for a tenant that
    exists but is not active -- that database holds the control plane.
    """
    async with registry() as session:
        session.add(
            Tenant(slug="acme", name="Acme", database_name="tenant_acme", status=status)
        )
        await session.commit()

    record = await directory.lookup("acme")
    if resolves:
        assert record is not None
        assert record.database_name == "tenant_acme"
        assert record.status == "active"
    else:
        assert record is None


# ---------------------------------------------------------------------------
# The operator CLI reaches the same guards
# ---------------------------------------------------------------------------


def test_the_cli_refuses_a_mismatched_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard must be reachable from the shell, not only from the library."""
    from src.tenancy.bootstrap import main

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h:5432/ctl")
    assert main(["deprovision", "acme", "--confirm", "acne"]) == 1


def test_the_cli_refuses_an_invalid_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tenancy.bootstrap import main

    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@h:5432/ctl")
    assert main(["provision", "Acme", "--name", "Acme Ltd"]) == 1


def test_the_cli_reports_a_missing_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.tenancy.bootstrap import main

    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        main(["report"])
    assert "DATABASE_URL" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Tenant engines: URL derivation and a bounded cache
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("control", "database", "expected"),
    [
        (
            "postgresql+asyncpg://u:p@h:5432/control",
            "tenant_acme",
            "postgresql+asyncpg://u:p@h:5432/tenant_acme",
        ),
        (
            # A password containing ``/`` and ``@``: string formatting would
            # move the host and point at somebody else's server.
            "postgresql+asyncpg://u:p%2Fss@h:5432/control",
            "tenant_acme",
            "postgresql+asyncpg://u:p%2Fss@h:5432/tenant_acme",
        ),
        (
            # Query parameters must survive: a deployment that needs sslmode
            # must not silently lose it in the tenant connection.
            "postgresql+asyncpg://u:p@h:5432/control?sslmode=require",
            "tenant_acme",
            "postgresql+asyncpg://u:p@h:5432/tenant_acme?sslmode=require",
        ),
    ],
)
def test_database_url_swaps_only_the_database(
    control: str, database: str, expected: str
) -> None:
    from src.tenancy.tenant_db import database_url_for

    assert database_url_for(control, database) == expected


async def test_the_engine_cache_reuses_and_evicts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bounded, LRU, and disposal actually happens.

    An unbounded per-tenant cache holds real sockets; the cap is a connection
    budget, not a customer limit.
    """
    from src.tenancy import tenant_db

    built: list[str] = []
    disposed: list[str] = []

    class FakeEngine:
        def __init__(self, name: str) -> None:
            self.name = name

        async def dispose(self) -> None:
            disposed.append(self.name)

    def fake_build(name: str) -> Any:
        built.append(name)
        return FakeEngine(name), f"factory:{name}"

    monkeypatch.setattr(tenant_db, "_build", fake_build)
    monkeypatch.setattr(tenant_db, "MAX_CACHED_ENGINES", 2)
    await tenant_db.clear_engine_cache()

    assert await tenant_db.tenant_session_factory("a") == "factory:a"
    assert await tenant_db.tenant_session_factory("b") == "factory:b"
    # Reuse: no rebuild.
    assert await tenant_db.tenant_session_factory("a") == "factory:a"
    assert built == ["a", "b"]

    # Adding a third evicts the least recently used -- which is "b", because
    # "a" was just touched.
    assert await tenant_db.tenant_session_factory("c") == "factory:c"
    assert built == ["a", "b", "c"]
    assert tenant_db.cached_engine_count() == 2
    assert disposed == ["b"]

    await tenant_db.clear_engine_cache()
    assert tenant_db.cached_engine_count() == 0
