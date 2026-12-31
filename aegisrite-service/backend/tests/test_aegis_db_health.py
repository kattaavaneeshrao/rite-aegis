"""Aegis's own database health (platform section of the Health page), against PostgreSQL."""

from collections.abc import Iterator

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.schemas.platform import AegisDatabaseRead
from app.services.aegis_db_health import (
    AegisDatabaseCheck,
    aegis_database_check,
    judge,
    read_aegis_database,
    schema_head,
)
from tests.helpers import auth_headers


@pytest.fixture(autouse=True)
def fresh_cache() -> Iterator[None]:
    aegis_database_check.forget()
    yield
    aegis_database_check.forget()


def read(**changes: object) -> AegisDatabaseRead:
    base: dict[str, object] = {
        "status": "ok",
        "reasons": [],
        "checked_at": "2026-11-17T00:00:00+00:00",
        "round_trip_ms": 3.0,
        "connections_used": 10,
        "connections_max": 100,
        "schema_current": "0072",
        "schema_head": "0072",
    }
    return AegisDatabaseRead.model_validate({**base, **changes})


def test_a_healthy_database_is_ok() -> None:
    assert judge(read()) == ("ok", ["Everything looks normal."])


def test_each_trouble_is_named_in_plain_words() -> None:
    status, reasons = judge(read(connections_used=85))
    assert status == "warn" and "85 of 100 connections" in reasons[0]
    status, reasons = judge(read(connections_used=97))
    assert status == "down" and "refuse new ones" in reasons[0]
    status, reasons = judge(read(round_trip_ms=900.0))
    assert status == "warn" and "slow to answer" in reasons[0]
    status, reasons = judge(read(longest_query_seconds=120.0))
    assert status == "warn" and "2 minutes" in reasons[0]
    status, reasons = judge(read(longest_transaction_seconds=1000.0))
    assert status == "warn" and "transaction has been open" in reasons[0]
    status, reasons = judge(read(oldest_idle_in_transaction_seconds=400.0))
    assert status == "warn" and "idle inside a transaction" in reasons[0]
    status, reasons = judge(read(schema_current="0070"))
    assert status == "warn" and "0070" in reasons[0] and "0072" in reasons[0]


def test_the_migration_head_is_known() -> None:
    assert schema_head() is not None


async def test_the_numbers_come_from_the_database(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        result = await read_aegis_database(session)
    assert result.status == "ok", result.reasons
    assert result.version is not None and result.version.startswith("PostgreSQL ")
    assert result.round_trip_ms is not None and result.round_trip_ms >= 0
    assert result.size_bytes and result.size_bytes > 0
    assert result.connections_used and result.connections_max
    assert result.connections_used <= result.connections_max
    assert result.schema_current == result.schema_head
    assert result.replicas == 0


async def test_an_old_schema_version_is_a_warning(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        head = await session.scalar(text("SELECT version_num FROM alembic_version"))
        await session.execute(text("UPDATE alembic_version SET version_num = '0001_old'"))
        try:
            result = await read_aegis_database(session)
        finally:
            await session.execute(text("UPDATE alembic_version SET version_num = :v"), {"v": head})
            await session.commit()
    assert result.status == "warn"
    assert "0001_old" in result.reasons[0]


async def test_a_database_that_cannot_answer_is_down() -> None:
    class Broken:
        async def execute(self, *_: object, **__: object) -> None:
            raise ConnectionError("gone")

        async def rollback(self) -> None:
            return None

    result = await read_aegis_database(Broken())  # type: ignore[arg-type]
    assert result.status == "down"
    assert "ConnectionError" in result.reasons[0]
    assert result.version is None


async def test_the_answer_is_kept_for_fifteen_seconds(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    now = [100.0]
    check = AegisDatabaseCheck(clock=lambda: now[0])
    async with session_factory() as session:
        first = await check(session)
        now[0] += 14
        assert await check(session) is first
        now[0] += 2
        assert await check(session) is not first


async def test_only_an_admin_may_read_it(db_client: AsyncClient) -> None:
    anonymous = await db_client.get("/api/v1/platform/database")
    assert anonymous.status_code == 401
    operator = await db_client.get(
        "/api/v1/platform/database", headers=await auth_headers(db_client, "Operator")
    )
    assert operator.status_code == 403
    admin = await db_client.get(
        "/api/v1/platform/database", headers=await auth_headers(db_client, "Admin")
    )
    assert admin.status_code == 200
    data = admin.json()["data"]
    assert data["status"] == "ok", data["reasons"]
    assert data["connections_max"] > 0
