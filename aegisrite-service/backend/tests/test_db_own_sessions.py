"""The database probe counts the app login's own sessions beside the server's (all users), and
Oracle's total counts user sessions against the `sessions` parameter."""

import sys
import types
from typing import Any

import pytest

from app.integrations import deep_checks
from app.integrations.deep_checks import DatabaseLogin
from tests.test_db_activity import AsyncFakeCursor


class PgConnection:
    def __init__(self, *, sees_all: bool) -> None:
        self.sees_all = sees_all
        self.sent: list[str] = []

    async def fetchval(self, query: str) -> Any:
        self.sent.append(query)
        if "pg_roles" in query:
            return self.sees_all
        if "SHOW max_connections" in query:
            return "100"
        if "usename = current_user" in query:
            return 3
        if "count(*)" in query:
            return 40
        return 1

    async def fetch(self, query: str, limit: int) -> list[tuple[Any, ...]]:
        return []

    async def close(self) -> None:
        return None


@pytest.mark.parametrize(("sees_all", "total"), [(True, 40), (False, None)])
async def test_postgres_counts_own_sessions_even_when_the_server_total_is_hidden(
    monkeypatch: pytest.MonkeyPatch, sees_all: bool, total: int | None
) -> None:
    conn = PgConnection(sees_all=sees_all)

    async def connect(**kwargs: Any) -> PgConnection:
        return conn

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    login = DatabaseLogin("PostgreSQL", "db", 5432, "app", "aegis_mon", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert sample.sessions_used == total
    assert sample.own_sessions == 3
    own_sql = next(q for q in conn.sent if "usename = current_user" in q)
    assert "backend_type = 'client backend'" in own_sql


class OracleCursor(AsyncFakeCursor):
    sent: list[str] = []

    async def execute(self, query: str) -> None:  # type: ignore[override]
        OracleCursor.sent.append(query)
        await AsyncFakeCursor.execute(self, query)

    async def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None

    def __enter__(self) -> "OracleCursor":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


async def test_oracle_counts_user_sessions_against_the_sessions_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    OracleCursor.sent = []

    class Conn:
        def cursor(self) -> OracleCursor:
            return OracleCursor(
                {
                    "username = USER": [(2,)],
                    "type = 'USER'": [(30,)],
                    "name = 'sessions'": [("472",)],
                }
            )

        async def close(self) -> None:
            return None

    async def connect_async(**kwargs: Any) -> Conn:
        return Conn()

    monkeypatch.setitem(sys.modules, "oracledb", types.SimpleNamespace(connect_async=connect_async))
    login = DatabaseLogin("Oracle", "db", 1521, "ORCL", "aegis_ro", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert (sample.sessions_used, sample.sessions_max, sample.own_sessions) == (30, 472, 2)
    sent = " | ".join(OracleCursor.sent)
    assert "name = 'sessions'" in sent and "'processes'" not in sent
    assert "FROM v$session WHERE type = 'USER'" in sent
    assert "username = USER AND type = 'USER'" in sent


async def test_oracle_without_the_v_views_leaves_every_count_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Conn:
        def cursor(self) -> OracleCursor:
            return OracleCursor({"v$session": RuntimeError("ORA-00942")})

        async def close(self) -> None:
            return None

    async def connect_async(**kwargs: Any) -> Conn:
        return Conn()

    monkeypatch.setitem(sys.modules, "oracledb", types.SimpleNamespace(connect_async=connect_async))
    login = DatabaseLogin("Oracle", "db", 1521, "ORCL", "aegis_ro", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert (sample.sessions_used, sample.sessions_max, sample.own_sessions) == (None, None, None)


async def test_mysql_counts_the_threads_of_its_own_user(monkeypatch: pytest.MonkeyPatch) -> None:
    class Cursor(AsyncFakeCursor):
        async def __aenter__(self) -> "Cursor":
            return self

        async def __aexit__(self, *exc: object) -> None:
            return None

        async def fetchone(self) -> Any:
            return self.rows[0] if self.rows else None

    class Conn:
        def cursor(self) -> Cursor:
            return Cursor(
                {
                    "information_schema.processlist": [(2,)],
                    "Threads_connected": [("Threads_connected", "9")],
                    "max_connections": [("max_connections", "151")],
                }
            )

        def close(self) -> None:
            return None

    async def connect(**kwargs: Any) -> Conn:
        return Conn()

    monkeypatch.setitem(sys.modules, "aiomysql", types.SimpleNamespace(connect=connect))
    login = DatabaseLogin("MySQL", "db", 3306, "appdb", "aegis_ro", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert (sample.sessions_used, sample.sessions_max, sample.own_sessions) == (9, 151, 2)
