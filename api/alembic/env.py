"""Alembic environment configuration for async SQLAlchemy."""

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from src.config.database import Base
from src.models.account import Account  # noqa: F401 — ensure models are loaded
from src.models.transaction import Posting, Transaction, VATLine  # noqa: F401 — ensure models are loaded
from src.models.user import User  # noqa: F401 — ensure models are loaded

# Alembic Config object
config = context.config

# Where to migrate, in precedence order:
#
# 1. ``config.attributes["database_url"]`` -- how the T6b fan-out points one
#    run at a specific tenant without touching process environment (mutating
#    ``DATABASE_URL`` to migrate a tenant would also redirect any request
#    served by the same process during the migration).
# 2. ``ALEMBIC_DATABASE_URL`` -- for a shell one-off.
# 3. ``DATABASE_URL`` -- the control database, the pre-T6b behaviour.
# 4. the local development default.
config.set_main_option(
    "sqlalchemy.url",
    config.attributes.get("database_url")
    or os.getenv("ALEMBIC_DATABASE_URL")
    or os.getenv(
        "DATABASE_URL",
        "postgresql+asyncpg://accounting:accounting@localhost:5432/accounting",
    ),
)

# Interpret the config file for Python logging
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# MetaData for autogenerate
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL and not an Engine,
    though an Engine is acceptable here as well.  By skipping the Engine
    creation we don't even need a DBAPI to be available.
    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode using async engine."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
