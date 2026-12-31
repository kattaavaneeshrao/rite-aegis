"""Migrations 0005 (step events) and 0006 (GitHub adapter) go up, down and up on a scratch database."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncConnection

from aegis_sdlc.db import migrate
from tests.integration.test_migrations import _admin, _run_with_connection

pytestmark = pytest.mark.integration

SCRATCH_DB = "aegis_sdlc_migration_0005_0006"
NEW_COLUMNS = {"head_sha", "ci_state", "git_polled_at"}


@pytest.fixture
def scratch_url(database_url: str) -> Iterator[str]:
    asyncio.run(_admin(database_url, f"DROP DATABASE IF EXISTS {SCRATCH_DB}"))
    asyncio.run(_admin(database_url, f"CREATE DATABASE {SCRATCH_DB}"))
    try:
        yield make_url(database_url).set(database=SCRATCH_DB).render_as_string(hide_password=False)
    finally:
        asyncio.run(_admin(database_url, f"DROP DATABASE IF EXISTS {SCRATCH_DB}"))


async def _columns(conn: AsyncConnection) -> set[str]:
    return await conn.run_sync(lambda s: {c["name"] for c in sa.inspect(s).get_columns("work_items")})


async def _has_deliveries(conn: AsyncConnection) -> bool:
    return await conn.run_sync(lambda s: "github_deliveries" in sa.inspect(s).get_table_names())


def _event_types(url: str) -> list[str]:
    async def read(conn: AsyncConnection) -> list[str]:
        rows = await conn.execute(
            sa.text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                " WHERE conname = 'ck_work_item_events_type'"
            )
        )
        return [r[0] for r in rows]

    return _run_with_connection(url, read)


def test_0005_and_0006_go_up_down_up(scratch_url: str) -> None:
    migrate.upgrade(scratch_url)
    assert _run_with_connection(scratch_url, _columns) >= NEW_COLUMNS
    assert _run_with_connection(scratch_url, _has_deliveries)
    assert "'step'" in _event_types(scratch_url)[0]

    migrate.downgrade(scratch_url, "0005_step_events")
    assert not NEW_COLUMNS & _run_with_connection(scratch_url, _columns)
    assert not _run_with_connection(scratch_url, _has_deliveries)
    assert "'step'" in _event_types(scratch_url)[0]

    migrate.downgrade(scratch_url, "0004_test_runs")
    assert "'step'" not in _event_types(scratch_url)[0]

    migrate.upgrade(scratch_url)
    assert _run_with_connection(scratch_url, _columns) >= NEW_COLUMNS
    assert _run_with_connection(scratch_url, _has_deliveries)
    assert "'step'" in _event_types(scratch_url)[0]
