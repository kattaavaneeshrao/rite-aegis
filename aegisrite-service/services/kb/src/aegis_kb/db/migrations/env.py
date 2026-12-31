"""Alembic environment (async). Conventions (TRD 14.4): backward-compatible expand / migrate /
contract steps, so rolling deploys never break; destructive changes ship one release later."""

from __future__ import annotations

import asyncio

import sqlalchemy as sa
from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.schema import CreateSchema

from aegis_kb.db.tables import SCHEMA, metadata

config = context.config
target_metadata = metadata
VERSION_TABLE = "kb_alembic_version"


def _include_object(obj: object, name: str | None, type_: str, reflected: bool, compare_to: object) -> bool:
    # only look at this service's schema; never touch other services' tables
    schema = getattr(obj, "schema", None)
    return not (type_ == "table" and schema not in (None, SCHEMA))


def _configure(connection: sa.Connection | None, url: str | None = None) -> None:
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        version_table_schema=SCHEMA,
        include_schemas=True,
        include_object=_include_object,
        compare_type=True,
        literal_binds=url is not None,
        dialect_opts={"paramstyle": "named"} if url else None,
    )


def _run(connection: sa.Connection) -> None:
    connection.execute(CreateSchema(SCHEMA, if_not_exists=True))  # the version table lives here
    _configure(connection)
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    engine = create_async_engine(config.get_main_option("sqlalchemy.url") or "")
    try:
        async with engine.connect() as conn:
            await conn.run_sync(_run)
            await conn.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    _configure(None, url=config.get_main_option("sqlalchemy.url"))
    with context.begin_transaction():
        context.run_migrations()
elif (existing := config.attributes.get("connection")) is not None:
    _run(existing)  # in-process use (tests): reuse the caller's connection
else:
    asyncio.run(_run_async())
