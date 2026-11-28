"""LIVE suite — ORM metadata vs the migrated Postgres schema.

Two defects lived here and neither was caught by a mocked suite:
``vat_returns`` gained four ORM columns that no migration created (every
VAT-return read failed on Postgres with "column ... does not exist"), and
a duplicate VAT return per period was possible until the unique index
landed. Both are schema facts — only a real migrated database can prove
them.

Gated like the rest of the live suite: set ``TEST_SCHEMA_DATABASE_URL`` to
a migrated database (e.g. the aa-run database on thebrick) and run

    TEST_SCHEMA_DATABASE_URL=postgresql+asyncpg://... \
        .venv/bin/python -m pytest tests/live/test_live_schema_drift.py

Read-only: introspection only, nothing is written.
"""

from __future__ import annotations

import importlib
import os
import pkgutil

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

URL = os.environ.get("TEST_SCHEMA_DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not URL, reason="TEST_SCHEMA_DATABASE_URL is not set (needs a migrated Postgres)"
)


def _load_all_models() -> None:
    """Import every model module so Base.metadata is complete."""
    import src.models as models_pkg

    for module in pkgutil.iter_modules(models_pkg.__path__):
        importlib.import_module(f"src.models.{module.name}")


async def _db_columns() -> dict[str, set[str]]:
    engine = create_async_engine(str(URL))
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT table_name, column_name "
                        "FROM information_schema.columns "
                        "WHERE table_schema = 'public'"
                    )
                )
            ).all()
    finally:
        await engine.dispose()
    have: dict[str, set[str]] = {}
    for table, column in rows:
        have.setdefault(str(table), set()).add(str(column))
    return have


async def test_every_orm_column_exists_in_the_database() -> None:
    """A model column with no migration breaks every read of that table."""
    from src.config.database import Base

    _load_all_models()
    have = await _db_columns()

    missing_tables = sorted(set(Base.metadata.tables) - set(have))
    assert missing_tables == [], f"tables never created by a migration: {missing_tables}"

    drift = {
        table: sorted({column.name for column in model.columns} - have[table])
        for table, model in Base.metadata.tables.items()
        if {column.name for column in model.columns} - have[table]
    }
    assert drift == {}, f"ORM columns missing from the database: {drift}"


async def test_one_vat_return_per_period_is_enforced_by_the_database() -> None:
    """Finding 26: the unique index, not just the service, holds the line."""
    engine = create_async_engine(str(URL))
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    text(
                        "SELECT indexname, indexdef FROM pg_indexes "
                        "WHERE tablename = 'vat_returns'"
                    )
                )
            ).all()
    finally:
        await engine.dispose()

    indexes = {str(name): str(ddl) for name, ddl in rows}
    assert "uq_vat_returns_period_id" in indexes, indexes
    assert "UNIQUE INDEX" in indexes["uq_vat_returns_period_id"].upper()
