"""T6b Alembic fan-out: is every tenant database at the same head?

The real migration chain is Postgres-only, so it cannot run here.  The fan-out
*mechanism* can be proven anyway, and is: these tests build a throwaway Alembic
project with one trivial SQLite migration, provision several databases at
different revisions, and check that the report names each one correctly and
that ``upgrade`` brings them all to head.

That is the honest claim.  What it does not cover is that *this application's*
chain applies to a fresh Postgres -- a property that predates T6b.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from src.tenancy.fanout import (
    DriftReport,
    TenantTarget,
    head_revision,
    read_current_revision,
    report_drift,
    upgrade_one,
    upgrade_targets,
)

ENV_PY = '''
import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

config = context.config
url = config.attributes["database_url"]


def do_run_migrations(connection):
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()


async def run():
    engine = create_async_engine(url)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


asyncio.run(run())
'''

V1 = '''
from alembic import op
import sqlalchemy as sa

revision = "0001"
down_revision = None


def upgrade():
    op.create_table("widgets", sa.Column("id", sa.Integer, primary_key=True))


def downgrade():
    op.drop_table("widgets")
'''

V2 = '''
from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"


def upgrade():
    op.create_table("gadgets", sa.Column("id", sa.Integer, primary_key=True))


def downgrade():
    op.drop_table("gadgets")
'''


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A two-revision Alembic project that runs on SQLite."""
    root = tmp_path / "chain"
    (root / "versions").mkdir(parents=True)
    (root / "env.py").write_text(ENV_PY)
    (root / "versions" / "0001_init.py").write_text(V1)
    (root / "versions" / "0002_more.py").write_text(V2)
    return root


def _url(path: Path) -> str:
    return f"sqlite+aiosqlite:///{path}"


async def _upgrade_to(url: str, project: Path, revision: str) -> None:
    """Bring ``url`` to ``revision``, not head -- how a genuinely-behind DB is made."""
    import asyncio

    def run() -> None:
        from alembic.config import Config

        from alembic import command

        config = Config()
        config.set_main_option("script_location", str(project))
        config.attributes["database_url"] = url
        command.upgrade(config, revision)

    await asyncio.to_thread(run)


async def _set_revision(path: Path, revision: str) -> None:
    """Rewrite the version marker without touching the schema.

    Not something a migration does -- it models a *corrupt* database, such as an
    old dump restored on top of a newer schema, and exists to prove that the
    upgrade reports such a tenant instead of hiding it.
    """
    engine = create_async_engine(_url(path))
    async with engine.connect() as connection:
        await connection.execute(
            text("UPDATE alembic_version SET version_num = :revision"),
            {"revision": revision},
        )
        await connection.commit()
    await engine.dispose()


# ---------------------------------------------------------------------------
# head_revision
# ---------------------------------------------------------------------------


def test_the_real_chain_has_exactly_one_head() -> None:
    """More than one head means an unmerged branch, and drift is unaskable."""
    assert head_revision() == "057"


def test_a_throwaway_chain_reports_its_own_head(project: Path) -> None:
    assert head_revision(project) == "0002"


# ---------------------------------------------------------------------------
# Reading one database
# ---------------------------------------------------------------------------


async def test_an_unmigrated_database_is_not_an_error(tmp_path: Path) -> None:
    """A fresh tenant has no ``alembic_version`` table.  That is expected.

    Reporting it as an error would make ``upgrade`` part of a deploy look
    broken for every new tenant.
    """
    current, state, detail = await read_current_revision(_url(tmp_path / "fresh.db"))
    assert (current, state, detail) == (None, "unmigrated", "")


async def test_an_unreachable_database_is_an_error(tmp_path: Path) -> None:
    current, state, detail = await read_current_revision(
        _url(tmp_path / "no-such-dir" / "missing.db")
    )
    assert current is None
    assert state == "error"
    assert detail


# ---------------------------------------------------------------------------
# report_drift
# ---------------------------------------------------------------------------


async def test_report_names_every_state(tmp_path: Path, project: Path) -> None:
    up_to_date = tmp_path / "up.db"
    behind = tmp_path / "behind.db"
    fresh = tmp_path / "fresh.db"

    await upgrade_one(TenantTarget("up", "tenant_up", _url(up_to_date)), project)
    await _upgrade_to(_url(behind), project, "0001")

    targets = [
        TenantTarget("up", "tenant_up", _url(up_to_date)),
        TenantTarget("behind", "tenant_behind", _url(behind)),
        TenantTarget("fresh", "tenant_fresh", _url(fresh)),
        TenantTarget("broken", "tenant_broken", _url(tmp_path / "nope" / "x.db")),
    ]

    reports = await report_drift(targets, head=head_revision(project))

    assert [(r.slug, r.state) for r in reports] == [
        ("up", "current"),
        ("behind", "behind"),
        ("fresh", "unmigrated"),
        ("broken", "error"),
    ]
    assert reports[1].current == "0001"
    assert reports[1].head == "0002"
    assert [r.at_head for r in reports] == [True, False, False, False]


async def test_report_keeps_the_order_it_was_given(tmp_path: Path, project: Path) -> None:
    targets = [
        TenantTarget(f"t{index}", f"tenant_t{index}", _url(tmp_path / f"{index}.db"))
        for index in reversed(range(4))
    ]
    reports = await report_drift(targets, head="0002")
    assert [r.slug for r in reports] == ["t3", "t2", "t1", "t0"]


async def test_report_never_guesses_a_state() -> None:
    """A report whose state is not one of the four must not exist."""

    async def reader(_url: str) -> Any:
        return "0001", "unmigrated", ""

    reports = await report_drift(
        [TenantTarget("a", "tenant_a", "url")], head="0002", reader=reader
    )
    assert reports[0].state in {"current", "behind", "unmigrated", "error"}
    assert isinstance(reports[0], DriftReport)


# ---------------------------------------------------------------------------
# upgrade
# ---------------------------------------------------------------------------


async def test_upgrade_brings_every_database_to_head(tmp_path: Path, project: Path) -> None:
    """The gate's second half, executed.

    Two databases: one freshly created, one pinned a revision back.  ``upgrade``
    must bring both to the same head and report no failures.
    """
    migrated_early = tmp_path / "early.db"
    fresh = tmp_path / "fresh.db"

    await _upgrade_to(_url(migrated_early), project, "0001")

    targets = [
        TenantTarget("fresh", "tenant_fresh", _url(fresh)),
        TenantTarget("early", "tenant_early", _url(migrated_early)),
    ]

    failures = await upgrade_targets(targets, script_location=project)
    assert failures == []

    reports = await report_drift(targets, head=head_revision(project))
    assert [r.state for r in reports] == ["current", "current"]


async def test_one_broken_database_does_not_block_the_others(
    tmp_path: Path, project: Path
) -> None:
    """A single corrupt tenant must not fail the deploy for every customer."""
    good = tmp_path / "good.db"
    targets = [
        TenantTarget("broken", "tenant_broken", _url(tmp_path / "nope" / "x.db")),
        TenantTarget("good", "tenant_good", _url(good)),
    ]

    failures = await upgrade_targets(targets, script_location=project)

    assert [slug for slug, _error in failures] == ["broken"]
    reports = await report_drift(
        [TenantTarget("good", "tenant_good", _url(good))], head=head_revision(project)
    )
    assert reports[0].state == "current"


async def test_an_inconsistent_database_is_reported_not_hidden(
    tmp_path: Path, project: Path
) -> None:
    """A marker rewound under a newer schema is corruption, and must fail loudly.

    Alembic is not idempotent across a rewound marker: upgrading re-runs a
    migration whose objects already exist.  The point is not that it fails --
    it must -- but that ``upgrade_targets`` says *which* tenant failed instead
    of letting one bad database abort the run with no attribution.
    """
    corrupt = tmp_path / "corrupt.db"
    await upgrade_one(TenantTarget("corrupt", "tenant_corrupt", _url(corrupt)), project)
    await _set_revision(corrupt, "0001")  # schema is at 0002; marker says 0001

    failures = await upgrade_targets(
        [TenantTarget("corrupt", "tenant_corrupt", _url(corrupt))],
        script_location=project,
    )

    assert len(failures) == 1
    slug, error = failures[0]
    assert slug == "corrupt"
    assert error and "gadgets" in error
