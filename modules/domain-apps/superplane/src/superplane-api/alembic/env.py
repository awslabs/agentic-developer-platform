"""Alembic environment configuration for async SQLAlchemy."""

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

# Import all models so they register with Base.metadata
import app.models  # noqa: F401
from alembic import context
from app.config import require_database_url, settings
from app.database import Base
from app.migration_version import SuperplanePostgresqlImpl  # noqa: F401
from app.schema_boundary import connect_args, schema_name

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

config.set_main_option("sqlalchemy.url", require_database_url().replace("%", "%%"))
domain_schema = schema_name(settings.superplane_db_schema)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode — generates SQL script."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=domain_schema,
    )
    with context.begin_transaction():
        # Preserve existing revision IDs and rows while accommodating the long
        # inherited identifiers. Fresh tables use the public implementation hook.
        context.execute(
            "ALTER TABLE IF EXISTS alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)"
        )
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table_schema=domain_schema,
    )
    with context.begin_transaction():
        # Preserve existing revision IDs and rows while accommodating the long
        # inherited identifiers. Fresh tables use the public implementation hook.
        context.execute(
            "ALTER TABLE IF EXISTS alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)"
        )
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args(
            settings.superplane_db_schema, require_database_url()
        ),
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
