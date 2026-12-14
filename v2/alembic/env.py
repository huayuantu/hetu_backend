import asyncio
from logging.config import fileConfig
from typing import Any

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import app.models.existing  # noqa: F401
from alembic import context
from app.core.config import settings
from app.models.base import Base
from app.models.v2_tables import (
    AuthPasskeyCredential,
    AuthRefreshSession,
    PortalDemoLead,
    ScadaCommandAudit,
    ScadaProcessGraph,
    ScadaQueryPreset,
)

# 仅管理 v2 新增表，绝不触碰现有 Django 表
V2_MANAGED_TABLES = {
    AuthPasskeyCredential.__tablename__,
    AuthRefreshSession.__tablename__,
    PortalDemoLead.__tablename__,
    ScadaCommandAudit.__tablename__,
    ScadaProcessGraph.__tablename__,
    ScadaQueryPreset.__tablename__,
}

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

config.set_main_option("sqlalchemy.url", settings.async_database_url)
target_metadata = Base.metadata


def include_object(
    _obj: Any,
    name: str | None,
    type_: str,
    _reflected: bool,
    _compare_to: Any,
) -> bool:
    if type_ == "table":
        return name in V2_MANAGED_TABLES
    return True


def run_migrations_offline() -> None:
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        include_object=include_object,
        version_table="alembic_version_v2",
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        include_object=include_object,
        version_table="alembic_version_v2",
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
