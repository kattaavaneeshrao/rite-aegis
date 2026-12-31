"""What a database is doing, collected on each probe by the signals service (Aegis v2 B3):
sessions and slow queries for PostgreSQL, MySQL/MariaDB, SQL Server and Oracle, with a clear note
when the read-only user lacks the grant. Drivers are mocked; a failing view never fails a probe."""

import sys
import types
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations import db_activity, deep_checks
from app.integrations.db_activity import (
    DbActivity,
    mysql_activity,
    normalize_sql,
    oracle_activity,
    postgres_activity,
    sqlserver_activity,
)
from app.integrations.deep_checks import DatabaseLogin
from app.integrations.testers import ConnectionResult
from app.models.db_sample import DbActivity as DbActivityRow
from app.signals.probes import ProbeOutcome, ProbeState, ProbeTarget, save_activity, save_probes

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)


def test_query_text_loses_its_literals_and_is_cut() -> None:
    text = "SELECT *\n  FROM users WHERE email = 'a.b@example.com' AND id = 42 AND x = 'it''s'"
    assert normalize_sql(text) == "SELECT * FROM users WHERE email = ? AND id = ? AND x = ?"
    assert normalize_sql(None) == ""
    assert len(normalize_sql("SELECT " + "a, " * 500)) == 300


def test_a_prepared_statements_parameters_are_kept_and_its_numbers_are_not() -> None:
    # pg_stat_statements writes `$1`; the live test showed `$?` before.
    assert (
        normalize_sql("WHERE id = $1 AND n > 5 AND m < 2.5") == "WHERE id = $1 AND n > ? AND m < ?"
    )


class FakePg:
    """An asyncpg connection answering by the view each query reads."""

    def __init__(self, *, sessions: Any = None, statements: Any = None) -> None:
        self.sessions, self.statements = sessions, statements

    async def fetch(self, query: str, limit: int) -> list[tuple[Any, ...]]:
        answer = self.statements if "pg_stat_statements" in query else self.sessions
        if isinstance(answer, Exception):
            raise answer
        return list(answer or [])


async def test_postgres_sessions_and_slow_queries() -> None:
    conn = FakePg(
        sessions=[("app", "api", "active", "Lock", "transactionid", 12.34, "UPDATE t SET a = 5")],
        statements=[("SELECT * FROM t WHERE id = $1", 900, 250.55, 225495.0)],
    )
    found = await postgres_activity(conn, can_see_sessions=True)
    assert found.note is None
    assert found.sessions == [
        {
            "user": "app",
            "application": "api",
            "state": "active",
            "wait": "Lock transactionid",
            "seconds": 12.3,
            "query": "UPDATE t SET a = ?",
        }
    ]
    assert (
        found.slow_queries
        == [
            {
                "query": "SELECT * FROM t WHERE id = $?",
                "calls": 900,
                "mean_ms": 250.6,
                "total_ms": 225495.0,
            }
        ]
        or found.slow_queries[0]["calls"] == 900
    )


async def test_postgres_says_which_grant_or_extension_is_missing() -> None:
    hidden = await postgres_activity(
        FakePg(statements=RuntimeError('relation "pg_stat_statements" does not exist')),
        can_see_sessions=False,
    )
    assert hidden.sessions == [] and hidden.slow_queries == []
    assert hidden.note is not None
    assert "grant it pg_monitor" in hidden.note
    assert "query text" in hidden.note
    assert "pg_stat_statements is not installed or not readable" in hidden.note


class FakeCursor:
    """A DB-API cursor answering by a keyword in the query (SQL Server's, pymssql, is sync)."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.rows: list[Any] = []

    def execute(self, query: str) -> None:
        self.rows = []
        for keyword, answer in self.answers.items():
            if keyword in query:
                if isinstance(answer, Exception):
                    raise answer
                self.rows = list(answer)
                return

    def fetchall(self) -> list[Any]:
        return self.rows

    def fetchone(self) -> Any:
        return self.rows[0] if self.rows else None


class AsyncFakeCursor(FakeCursor):
    """The same, as aiomysql's and python-oracledb's async cursors are."""

    async def execute(self, query: str) -> None:  # type: ignore[override]
        FakeCursor.execute(self, query)

    async def fetchall(self) -> list[Any]:  # type: ignore[override]
        return self.rows


def test_the_row_limits_written_into_the_queries_are_the_modules_own() -> None:
    sessions, slow = db_activity.MAX_SESSIONS, db_activity.MAX_SLOW_QUERIES
    assert f"SELECT TOP {sessions} " in db_activity._SQLSERVER_SESSIONS
    assert f"SELECT TOP {slow} " in db_activity._SQLSERVER_SLOW
    assert f"FETCH FIRST {sessions} ROWS ONLY" in db_activity._ORACLE_SESSIONS
    assert f"FETCH FIRST {sessions} ROWS ONLY" in db_activity._ORACLE_SESSIONS_PLAIN
    assert f"FETCH FIRST {slow} ROWS ONLY" in db_activity._ORACLE_SLOW


async def test_mysql_without_process_privilege_or_performance_schema_says_so() -> None:
    cursor = AsyncFakeCursor(
        {"PROCESSLIST": [], "performance_schema": RuntimeError("SELECT command denied")}
    )
    found = await mysql_activity(cursor)
    assert found.sessions == [] and found.slow_queries == []
    assert found.note is not None
    assert "grant the read-only user PROCESS on *.*" in found.note
    assert "SELECT on performance_schema.*" in found.note


async def test_mysql_sessions_and_digests() -> None:
    cursor = AsyncFakeCursor(
        {
            "PROCESSLIST": [
                ("app", "shop", "Query", 31, "Sending data", "SELECT * FROM o WHERE id = 7")
            ],
            "performance_schema": [("SELECT * FROM `o` WHERE `id` = ?", 50, 800.123, 40006.0)],
        }
    )
    found = await mysql_activity(cursor)
    assert found.note is None
    assert found.sessions[0]["query"] == "SELECT * FROM o WHERE id = ?"
    assert found.sessions[0]["seconds"] == 31.0
    assert found.slow_queries[0]["mean_ms"] == 800.1


def test_sql_server_needs_view_server_state() -> None:
    denied = FakeCursor({"HAS_PERMS_BY_NAME": [(0,)]})
    found = sqlserver_activity(denied)
    assert found == DbActivity(note=found.note) and found.note is not None
    assert "VIEW SERVER STATE" in found.note

    allowed = FakeCursor(
        {
            "HAS_PERMS_BY_NAME": [(1,)],
            "dm_exec_sessions": [("sa_app", "orders", "running", "LCK_M_X", 12.5, "SELECT 1")],
            "dm_exec_query_stats": [("SELECT * FROM o", 10, 99.5, 995.0)],
        }
    )
    ok = sqlserver_activity(allowed)
    assert ok.note is None
    assert ok.sessions[0]["wait"] == "LCK_M_X"
    assert ok.slow_queries[0]["calls"] == 10


async def test_oracle_without_the_v_dollar_grant_says_so() -> None:
    cursor = AsyncFakeCursor(
        {
            "v$session": RuntimeError("ORA-00942: table or view does not exist"),
            "parsing_schema_name": RuntimeError("ORA-00942: table or view does not exist"),
        }
    )
    found = await oracle_activity(cursor)
    assert found.sessions == [] and found.slow_queries == []
    assert found.note is not None
    assert "SELECT on v$session" in found.note and "SELECT on v$sql" in found.note
    assert "ORA-00942" in found.note


async def test_oracle_with_only_the_documented_v_session_grant_still_lists_sessions() -> None:
    """Live (Oracle Free 23ai): the runbook grants v_$session and v_$parameter only. The sessions
    query joined v$sql, so the user saw no sessions at all; now it lists them without text."""
    cursor = AsyncFakeCursor(
        {
            "LEFT JOIN v$sql": RuntimeError(
                'ORA-00942: table or view "SYS"."V_$SQL" does not exist'
            ),
            "v$session s": [("APP", "python", "ACTIVE", "Idle", 5.0, None)],
            "parsing_schema_name": RuntimeError("ORA-00942: table or view does not exist"),
        }
    )
    found = await oracle_activity(cursor)
    assert found.sessions == [
        {
            "user": "APP",
            "application": "python",
            "state": "ACTIVE",
            "wait": "Idle",
            "seconds": 5.0,
            "query": "",
        }
    ]
    assert found.note is not None
    assert "session statements are not readable: grant the read-only user SELECT on v$sql" in (
        found.note
    )
    assert "slow queries are not readable" in found.note


# --- on the probe's own connection ---


class FakeAsyncpgConnection:
    def __init__(self) -> None:
        self.closed = False

    async def fetchval(self, query: str) -> Any:
        if "pg_roles" in query:
            return True
        if "SHOW max_connections" in query:
            return "100"
        if "count(*)" in query:
            return 7
        return 1

    async def fetch(self, query: str, limit: int) -> list[tuple[Any, ...]]:
        if "pg_stat_statements" in query:
            raise RuntimeError("permission denied for view pg_stat_statements")
        return [("app", "api", "idle in transaction", None, None, 301.0, "BEGIN")]

    async def close(self) -> None:
        self.closed = True


async def test_the_postgres_probe_reads_activity_on_the_same_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeAsyncpgConnection()

    async def connect(**kwargs: Any) -> FakeAsyncpgConnection:
        return connection

    monkeypatch.setitem(sys.modules, "asyncpg", types.SimpleNamespace(connect=connect))
    login = DatabaseLogin("PostgreSQL", "db", 5432, "app", "aegis_mon", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert (sample.sessions_used, sample.sessions_max) == (7, 100)
    assert sample.activity is not None
    assert sample.activity.sessions[0]["state"] == "idle in transaction"
    assert sample.activity.note is not None and "pg_stat_statements" in sample.activity.note
    assert connection.closed


async def test_activity_that_fails_or_hangs_never_fails_the_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken() -> DbActivity:
        raise RuntimeError("boom")

    assert await deep_checks._collected(broken()) is None
    monkeypatch.setattr(deep_checks, "ACTIVITY_SECONDS", 0.01)

    async def hangs() -> DbActivity:
        import asyncio

        await asyncio.sleep(5)
        return DbActivity()

    assert await deep_checks._collected(hangs()) is None


# --- stored by the signals service ---


def target(component_id: str = "db") -> ProbeTarget:
    return ProbeTarget(
        "RITESYNC",
        "LOCAL_STACK",
        uuid.uuid4(),
        component_id,
        "DB",
        "database",
        {"engine": "PostgreSQL"},
    )


async def test_the_latest_activity_replaces_the_last_one_per_box(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    box = target()
    async with session_factory() as session:
        await save_activity(session, box, DbActivity([{"user": "a"}], [], "first"), NOW)
        await session.commit()
        await save_activity(
            session, box, DbActivity([], [{"query": "SELECT ?", "calls": 1}], None), NOW
        )
        await save_activity(session, target("other"), DbActivity(), NOW)
        await session.commit()
        rows = (await session.execute(select(DbActivityRow))).scalars().all()
    by_box = {r.component_id: r for r in rows}
    assert sorted(by_box) == ["db", "other"]
    assert by_box["db"].sessions == [] and by_box["db"].note is None
    assert by_box["db"].slow_queries == [{"query": "SELECT ?", "calls": 1}]


async def test_a_saved_database_probe_keeps_its_activity(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.integrations.deep_checks import DbSample
    from app.models.product import Environment, Product

    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
    box = ProbeTarget(
        "RITESYNC", "LOCAL_STACK", env.id, "db", "DB", "database", {"engine": "PostgreSQL"}
    )
    activity = DbActivity([{"user": "app", "seconds": 3.0}], [], "no pg_stat_statements")
    outcome = ProbeOutcome(
        box,
        ConnectionResult(True, "Signed in", 20),
        ProbeState(),
        NOW,
        sample=DbSample(10, 2, 5, 100, activity),
    )

    await save_probes(session_factory, [outcome])

    async with session_factory() as session:
        row = (await session.execute(select(DbActivityRow))).scalar_one()
    assert (row.component_id, row.sessions, row.note) == (
        "db",
        [{"user": "app", "seconds": 3.0}],
        "no pg_stat_statements",
    )


# --- the documented read-only users sign in with no schema or database named (live finding) ---


async def test_mysql_signs_in_without_naming_a_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runbook's MySQL user has USAGE on *.* only, so naming `appdb` on the box was refused
    with 1044 Access denied. Only server-level views are read: no `db` is passed."""
    seen: dict[str, Any] = {}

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
                    "Threads_connected": [("Threads_connected", "4")],
                    "max_connections": [("max_connections", "151")],
                }
            )

        def close(self) -> None:
            return None

    async def connect(**kwargs: Any) -> Conn:
        seen.update(kwargs)
        return Conn()

    monkeypatch.setitem(sys.modules, "aiomysql", types.SimpleNamespace(connect=connect))
    login = DatabaseLogin("MySQL", "db", 3306, "appdb", "aegis_ro", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert "db" not in seen and "database" not in seen
    assert (sample.sessions_used, sample.sessions_max) == (4, 151)


async def test_sql_server_signs_in_without_naming_a_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runbook's login has VIEW SERVER STATE and no user in any database, so naming one on
    the box failed with 18456. No `database` is passed."""
    seen: dict[str, Any] = {}

    class Cursor(FakeCursor):
        pass

    class Conn:
        def cursor(self) -> Cursor:
            return Cursor({"HAS_PERMS_BY_NAME": [(0,)]})

        def close(self) -> None:
            return None

    def connect(**kwargs: Any) -> Conn:
        seen.update(kwargs)
        return Conn()

    monkeypatch.setitem(sys.modules, "pymssql", types.SimpleNamespace(connect=connect))
    login = DatabaseLogin("SQL Server", "db", 1433, "appdb", "aegis_ro", "secret")

    sample = await deep_checks.sample_database(login, 5)

    assert "database" not in seen
    assert sample.sessions_used is None
    assert sample.activity is not None and "VIEW SERVER STATE" in (sample.activity.note or "")
