"""Whether a database's connection use can be read, and what to grant when it can't: the right
check before counting SQL Server's sessions, the box's Test button, and the grant hints."""

from pathlib import Path
from typing import Any

import pytest

from app.integrations import db_grants
from app.integrations.deep_checks import (
    SAMPLE_ENGINES,
    DatabaseLogin,
    DbSample,
    _both,
    _sqlserver_sessions,
)
from app.integrations.testers import ConnectionTester

RUNBOOK = Path(__file__).resolve().parents[2] / "docs" / "runbooks" / "adding-an-application.md"


class FakeCursor:
    """Answers the SQL Server queries from a table; records every statement."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.seen: list[str] = []
        self._row: tuple[Any, ...] = ()

    def execute(self, sql: str) -> None:
        self.seen.append(sql)
        for key, value in self.answers.items():
            if key in sql:
                if isinstance(value, Exception):
                    raise value
                self._row = (value,)
                return
        raise AssertionError(f"unexpected query: {sql}")

    def fetchone(self) -> tuple[Any, ...]:
        return self._row


def test_sql_server_counts_sessions_only_with_view_server_state() -> None:
    granted = FakeCursor(
        {"HAS_PERMS_BY_NAME": 1, "sys.dm_exec_sessions": 46, "@@MAX_CONNECTIONS": 32767}
    )
    assert _sqlserver_sessions(granted) == (46, 32767)

    # Without the right the view lists only the caller's own session (a silent 1): never counted.
    denied = FakeCursor({"HAS_PERMS_BY_NAME": 0, "sys.dm_exec_sessions": 1})
    assert _sqlserver_sessions(denied) == (None, None)
    assert not any("dm_exec_sessions" in sql for sql in denied.seen)

    unknown = FakeCursor({"HAS_PERMS_BY_NAME": None, "sys.dm_exec_sessions": 1})
    assert _sqlserver_sessions(unknown) == (None, None)

    broken = FakeCursor({"HAS_PERMS_BY_NAME": RuntimeError("no such function")})
    assert _sqlserver_sessions(broken) == (None, None)


def test_a_half_read_pair_is_unknown() -> None:
    assert _both(46, 100) == (46, 100)
    assert _both(46, None) == (None, None)  # e.g. Oracle: v$session readable, v$parameter not
    assert _both(None, 100) == (None, None)


def test_every_sampled_engine_has_a_grant_hint_and_the_runbook_has_its_statement() -> None:
    assert set(db_grants.GRANT_HINT) == set(SAMPLE_ENGINES)
    assert all(hint and not hint.endswith(".") for hint in db_grants.GRANT_HINT.values())
    assert "pg_monitor" in db_grants.GRANT_HINT["PostgreSQL"]
    assert "v_$session" in db_grants.GRANT_HINT["Oracle"]
    assert "v_$parameter" in db_grants.GRANT_HINT["Oracle"]
    assert "USAGE" in db_grants.GRANT_HINT["MySQL"]
    assert "VIEW SERVER STATE" in db_grants.GRANT_HINT["SQL Server"]
    assert db_grants.sessions_note("SQL Server") == (
        "Connection use can't be read: grant VIEW SERVER STATE to this user"
    )
    assert db_grants.sessions_note("Fabric") is None
    if RUNBOOK.exists():  # the matching statements are in the runbook
        text = RUNBOOK.read_text(encoding="utf-8")
        for statement in ("GRANT pg_monitor", "GRANT SELECT ON v_$session", "GRANT USAGE ON *.*"):
            assert statement in text
        assert "GRANT VIEW SERVER STATE" in text


def make_tester(
    sample: DbSample | Exception, version: str = "PostgreSQL 16.10"
) -> ConnectionTester:
    async def tcp(host: str, port: int) -> bytes:
        return b""

    async def database(login: DatabaseLogin, timeout: float) -> str:
        return version

    async def sampler(login: DatabaseLogin, timeout: float) -> DbSample:
        if isinstance(sample, Exception):
            raise sample
        return sample

    return ConnectionTester(
        tcp=tcp,
        resolve=lambda host: None,
        database=database,
        sampler=sampler,
    )


def values(engine: str, **extra: Any) -> dict[str, Any]:
    return {
        "engine": engine,
        "host": "db.example.com",
        "port": 5432,
        "database": "app",
        "username": "aegis_mon",
        **extra,
    }


async def test_the_test_button_says_the_connections_in_use() -> None:
    tester = make_tester(DbSample(40, 6, 46, 100))
    result = await tester.test("database", values("PostgreSQL"), {"password": "x"})
    assert (result.ok, result.detail) == (
        True,
        "Signed in as aegis_mon (read-only) · PostgreSQL 16.10 · connections 46 of 100",
    )


@pytest.mark.parametrize(
    ("engine", "version", "first"),
    [
        ("PostgreSQL", "PostgreSQL 16.10", "PostgreSQL 16.10"),
        ("Oracle", "Oracle 19.21.0.0.0", "Oracle 19.21.0.0.0"),
        ("MySQL", "", "query 6 ms"),
        ("SQL Server", "", "query 6 ms"),
    ],
)
async def test_an_unreadable_count_still_passes_and_names_the_grant(
    engine: str, version: str, first: str
) -> None:
    tester = make_tester(DbSample(40, 6), version)
    result = await tester.test("database", values(engine), {"password": "x"})
    assert result.ok
    assert result.detail == (
        f"Signed in as aegis_mon (read-only) · {first} · "
        f"connection use can't be read: {db_grants.GRANT_HINT[engine]}"
    )


async def test_the_test_button_reads_the_count_for_mysql_and_sql_server_too() -> None:
    for engine in ("MySQL", "SQL Server"):
        result = await make_tester(DbSample(40, 6, 12, 151)).test(
            "database", values(engine), {"password": "x"}
        )
        assert result.ok and result.detail.endswith("query 6 ms · connections 12 of 151")


async def test_a_count_that_fails_to_load_never_fails_the_test() -> None:
    for failure in (RuntimeError("boom"), ImportError("no driver"), TimeoutError()):
        result = await make_tester(failure).test("database", values("Oracle"), {"password": "x"})
        assert result.ok
        assert result.detail == (
            "Signed in as aegis_mon (read-only) · PostgreSQL 16.10 · "
            "connection use couldn't be checked"
        )


async def test_a_port_only_engine_is_unchanged() -> None:
    result = await make_tester(DbSample(1, 1, 1, 1)).test(
        "database", values("Fabric", port=1433), {"password": "x"}
    )
    assert result.ok and "db.example.com:1433 is reachable" in result.detail
    assert "connection" not in result.detail


async def test_postgres_counts_every_session_only_for_a_user_who_may_see_them(
    db_engine: Any,
) -> None:
    """Against the real test database: without pg_monitor the view hides the other users'
    sessions, so a count would be 1 (the caller's own) and is left unknown instead."""
    from sqlalchemy import text
    from sqlalchemy.engine import make_url

    from app.integrations.deep_checks import sample_database

    url = make_url(str(db_engine.url))
    role = "aegis_use_probe"
    async with db_engine.connect() as admin:
        await admin.execution_options(isolation_level="AUTOCOMMIT")
        await admin.execute(text(f"DROP ROLE IF EXISTS {role}"))
        try:
            await admin.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD 'probe_pw'"))
        except Exception:
            pytest.skip("the test database user may not create roles")
        try:
            login = DatabaseLogin(
                "PostgreSQL", url.host or "", url.port or 5432, url.database or "", role, "probe_pw"
            )
            plain = await sample_database(login, 5.0)
            assert (plain.sessions_used, plain.sessions_max) == (None, None)
            await admin.execute(text(f"GRANT pg_monitor TO {role}"))
            granted = await sample_database(login, 5.0)
            assert granted.sessions_used is not None and granted.sessions_used >= 2
            assert granted.sessions_max and granted.sessions_max >= granted.sessions_used
        finally:
            await admin.execute(text(f"DROP OWNED BY {role}"))
            await admin.execute(text(f"DROP ROLE IF EXISTS {role}"))
