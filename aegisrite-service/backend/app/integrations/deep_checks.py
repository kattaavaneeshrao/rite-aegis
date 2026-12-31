"""Read-only checks of the databases and Kafka on a System Map (story M-10), beyond reaching their
port. Test connection and the probes both use them.

- PostgreSQL and Oracle: sign in with the box's read-only user and ask the version; nothing is
  written (PostgreSQL's session is read-only besides). Oracle uses python-oracledb in thin mode,
  so no Oracle client is in the image. SQL Server, Fabric and MySQL are still checked by their
  port only.
- Samples (database monitoring): the connect time, the time of a `SELECT 1`, and how many sessions
  are in use against the server's limit, for PostgreSQL, Oracle, MySQL/MariaDB (aiomysql) and SQL
  Server (pymssql, in a thread). Fixed system queries only, never a user's data. A server that
  won't say its sessions (a user without the privilege) gives null, never an error. The same
  connection also reads the latest sessions and slowest queries (app.integrations.db_activity),
  for Diagnose's `db_activity` tool; a missing grant gives a note, never an error.
- Kafka: the box's consumer group's lag, its committed offsets against the partitions' ends,
  summed. Over the box's `max_lag`, the check fails.
- Security (story S-01): whether a database box's read-only user could in fact change data,
  from the catalogue (its privileges and the tables it owns); still nothing is written.

Each takes the address Aegis has already allowed (app.integrations.addresses) and gives up after
the timeout. Credentials are never part of what it returns.
"""

import asyncio
import ssl
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.integrations.db_activity import (
    DbActivity,
    mysql_activity,
    oracle_activity,
    postgres_activity,
    sqlserver_activity,
)

DEEP_ENGINES = ("PostgreSQL", "Oracle")
# The engines that are sampled (connect time, query time, sessions); Fabric is port-only.
SAMPLE_ENGINES = ("PostgreSQL", "Oracle", "MySQL", "SQL Server")
# What the database is doing is read within this, so a slow catalogue view never fails a probe.
ACTIVITY_SECONDS = 3.0
KAFKA_SECURITY = ("Plaintext", "SASL_SSL (PLAIN)", "SASL_SSL (SCRAM-SHA-512)")


@dataclass(frozen=True)
class DatabaseLogin:
    engine: str
    host: str
    port: int
    database: str
    username: str
    password: str


# Signs in and answers the server's version; raises on any failure.
DatabaseCheck = Callable[[DatabaseLogin, float], Awaitable[str]]


async def check_database(login: DatabaseLogin, timeout: float) -> str:
    if login.engine == "PostgreSQL":
        import asyncpg

        conn = await asyncpg.connect(
            host=login.host,
            port=login.port,
            database=login.database or None,
            user=login.username,
            password=login.password,
            timeout=timeout,
            server_settings={"default_transaction_read_only": "on"},
        )
        try:
            version = await conn.fetchval("SHOW server_version")
        finally:
            await conn.close()
        return f"PostgreSQL {version}"
    if login.engine == "Oracle":
        import oracledb

        oracle = await oracledb.connect_async(
            user=login.username,
            password=login.password,
            dsn=f"{login.host}:{login.port}/{login.database}",
            tcp_connect_timeout=timeout,
        )
        try:
            with oracle.cursor() as cursor:
                await cursor.execute("SELECT 1 FROM DUAL")
            version = oracle.version
        finally:
            await oracle.close()
        return f"Oracle {version}"
    raise ValueError(f"{login.engine} has no read-only check yet")


@dataclass(frozen=True)
class DbSample:
    """One probe of a database: how long signing in took, how long `SELECT 1` took (both in ms)
    and the sessions in use against the limit (None when the user may not read them)."""

    connect_ms: int
    query_ms: int
    sessions_used: int | None = None
    sessions_max: int | None = None
    # Aegis v2 B3: the latest sessions and slowest queries, read on the same connection.
    activity: DbActivity | None = None
    # The sessions of the login Aegis signed in with (None when they could not be counted).
    own_sessions: int | None = None

    @property
    def response_ms(self) -> int:
        return self.connect_ms + self.query_ms


# Signs in, times it, and answers the sample; raises on any failure, ImportError when the
# engine's driver isn't installed.
DatabaseSampler = Callable[[DatabaseLogin, float], Awaitable[DbSample]]


def _ms(started: float) -> int:
    return max(int((time.monotonic() - started) * 1000), 0)


def _count(value: object) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _both(used: int | None, limit: int | None) -> tuple[int | None, int | None]:
    """Sessions are shown only with the limit they are measured against: a half-read pair
    (say, the sessions are readable but the limit is not) is unknown, never a misleading number."""
    return (used, limit) if used is not None and limit is not None else (None, None)


async def _collected(collecting: Awaitable[DbActivity]) -> DbActivity | None:
    """What the database is doing, or None: it never fails a probe."""
    try:
        return await asyncio.wait_for(collecting, ACTIVITY_SECONDS)
    except Exception:  # includes the timeout
        return None


_PG_CAN_SEE_SESSIONS = """
SELECT rolsuper OR pg_has_role(current_user, 'pg_read_all_stats', 'MEMBER')
  FROM pg_roles WHERE rolname = current_user
"""


async def _sample_postgres(login: DatabaseLogin, timeout: float) -> DbSample:
    import asyncpg

    started = time.monotonic()
    conn = await asyncpg.connect(
        host=login.host,
        port=login.port,
        database=login.database or None,
        user=login.username,
        password=login.password,
        timeout=timeout,
        server_settings={"default_transaction_read_only": "on"},
    )
    connect_ms = _ms(started)
    try:
        started = time.monotonic()
        await conn.fetchval("SELECT 1")
        query_ms = _ms(started)
        used = limit = None
        can_see = False
        own: int | None = None
        try:
            # The login's own sessions are always visible to it, with or without pg_monitor.
            own = _count(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE usename = current_user AND backend_type = 'client backend'"
                )
            )
        except Exception:
            own = None
        try:
            # Without pg_monitor (or pg_read_all_stats) the view still lists the other users'
            # sessions but hides what they are, so only the caller's own would be counted.
            can_see = bool(await conn.fetchval(_PG_CAN_SEE_SESSIONS))
            if not can_see:
                raise PermissionError("pg_stat_activity is hidden from this user")
            # Client sessions only: the server's own workers don't count against the limit.
            used = _count(
                await conn.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE backend_type = 'client backend'"
                )
            )
            limit = _count(await conn.fetchval("SHOW max_connections"))
        except Exception:  # sessions are optional
            used = limit = None
        activity = await _collected(postgres_activity(conn, can_see_sessions=can_see))
    finally:
        await conn.close()
    return DbSample(connect_ms, query_ms, *_both(used, limit), activity, own)


async def _sample_oracle(login: DatabaseLogin, timeout: float) -> DbSample:
    import oracledb

    started = time.monotonic()
    oracle = await oracledb.connect_async(
        user=login.username,
        password=login.password,
        dsn=f"{login.host}:{login.port}/{login.database}",
        tcp_connect_timeout=timeout,
    )
    connect_ms = _ms(started)
    try:
        with oracle.cursor() as cursor:
            started = time.monotonic()
            await cursor.execute("SELECT 1 FROM DUAL")
            await cursor.fetchall()
            query_ms = _ms(started)
            used = limit = None
            own: int | None = None
            try:
                # User sessions only (background processes are not sessions anyone opened),
                # against the `sessions` parameter, which is what refuses the next sign-in.
                await cursor.execute("SELECT COUNT(*) FROM v$session WHERE type = 'USER'")
                used = _count((await cursor.fetchone() or (None,))[0])
                await cursor.execute("SELECT value FROM v$parameter WHERE name = 'sessions'")
                limit = _count((await cursor.fetchone() or (None,))[0])
                await cursor.execute(
                    "SELECT COUNT(*) FROM v$session WHERE username = USER AND type = 'USER'"
                )
                own = _count((await cursor.fetchone() or (None,))[0])
            except Exception:  # no privilege on the v$ views: sessions stay unknown
                used = limit = own = None
            activity = await _collected(oracle_activity(cursor))
    finally:
        await oracle.close()
    return DbSample(connect_ms, query_ms, *_both(used, limit), activity, own)


async def _sample_mysql(login: DatabaseLogin, timeout: float) -> DbSample:
    import aiomysql

    started = time.monotonic()
    conn = await aiomysql.connect(
        host=login.host,
        port=login.port,
        user=login.username,
        password=login.password,
        # No default database: only server-level views are read, and the documented read-only
        # user (USAGE on *.*) is refused when it names a schema it has no privilege on.
        connect_timeout=timeout,
    )
    connect_ms = _ms(started)
    try:
        async with conn.cursor() as cursor:
            started = time.monotonic()
            await cursor.execute("SELECT 1")
            await cursor.fetchall()
            query_ms = _ms(started)
            used = limit = None
            own: int | None = None
            try:
                # Without PROCESS the list holds only the caller's own threads, which is what is
                # counted; with it, the threads of the same user.
                await cursor.execute(
                    "SELECT COUNT(*) FROM information_schema.processlist "
                    "WHERE user = SUBSTRING_INDEX(USER(), '@', 1)"
                )
                own = _count((await cursor.fetchone() or (None,))[0])
            except Exception:
                own = None
            try:
                await cursor.execute("SHOW GLOBAL STATUS LIKE 'Threads_connected'")
                used = _count((await cursor.fetchone() or (None, None))[1])
                await cursor.execute("SHOW VARIABLES LIKE 'max_connections'")
                limit = _count((await cursor.fetchone() or (None, None))[1])
            except Exception:
                used = limit = None
            activity = await _collected(mysql_activity(cursor))
    finally:
        conn.close()
    return DbSample(connect_ms, query_ms, *_both(used, limit), activity, own)


def _sqlserver_sessions(cursor: Any) -> tuple[int | None, int | None]:
    """The user sessions and the limit; unknown without VIEW SERVER STATE. Without that right
    sys.dm_exec_sessions raises no error but lists only the caller's own session, so the count
    would silently be 1: the right is checked first."""
    try:
        cursor.execute("SELECT HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW SERVER STATE')")
        if _count((cursor.fetchone() or (None,))[0]) != 1:
            return None, None
        cursor.execute("SELECT COUNT(*) FROM sys.dm_exec_sessions WHERE is_user_process = 1")
        used = _count((cursor.fetchone() or (None,))[0])
        cursor.execute("SELECT @@MAX_CONNECTIONS")
        limit = _count((cursor.fetchone() or (None,))[0])
    except Exception:
        return None, None
    return _both(used, limit)


def _sample_sqlserver_sync(login: DatabaseLogin, timeout: float) -> DbSample:
    import pymssql

    seconds = max(int(timeout), 1)
    started = time.monotonic()
    conn = pymssql.connect(
        server=login.host,
        port=str(login.port),
        user=login.username,
        password=login.password,
        # No database: only server-level views are read, and the documented login (VIEW SERVER
        # STATE, no user in any database) is refused when it names one.
        login_timeout=seconds,
        timeout=seconds,
    )
    connect_ms = _ms(started)
    try:
        cursor = conn.cursor()
        started = time.monotonic()
        cursor.execute("SELECT 1")
        cursor.fetchall()
        query_ms = _ms(started)
        used, limit = _sqlserver_sessions(cursor)
        try:
            cursor.execute(
                "SELECT COUNT(*) FROM sys.dm_exec_sessions "
                "WHERE is_user_process = 1 AND login_name = SUSER_SNAME()"
            )
            own: int | None = _count((cursor.fetchone() or (None,))[0])
        except Exception:
            own = None
        try:
            activity: DbActivity | None = sqlserver_activity(cursor)
        except Exception:  # what the database is doing is optional
            activity = None
    finally:
        conn.close()
    return DbSample(connect_ms, query_ms, *_both(used, limit), activity, own)


async def sample_database(login: DatabaseLogin, timeout: float) -> DbSample:
    """Sign in read-only, time the sign-in and a `SELECT 1`, and count the sessions."""
    if login.engine == "PostgreSQL":
        return await _sample_postgres(login, timeout)
    if login.engine == "Oracle":
        return await _sample_oracle(login, timeout)
    if login.engine == "MySQL":
        return await _sample_mysql(login, timeout)
    if login.engine == "SQL Server":
        return await asyncio.to_thread(_sample_sqlserver_sync, login, timeout)
    raise ValueError(f"{login.engine} is not sampled")


# What the box's user could change, said plainly; empty when it can only read. Raises on failure.
WriteCheck = Callable[[DatabaseLogin, float], Awaitable[list[str]]]

# PostgreSQL: the tables (outside the system schemas) the user may insert into, update, delete
# from or empty, counting what it gets through its roles, and whether it is a superuser.
_PG_WRITES = """
SELECT
  (SELECT rolsuper FROM pg_roles WHERE rolname = current_user) AS superuser,
  (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE c.relkind IN ('r', 'p')
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg_toast%'
      AND (has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE')
        OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE'))
  ) AS writable
"""
# Oracle: system privileges that change any table, the tables the user owns, and the tables it
# may change through a grant, to itself or to a role it has.
_ORACLE_ANY = """
SELECT privilege FROM session_privs
 WHERE privilege IN ('INSERT ANY TABLE', 'UPDATE ANY TABLE', 'DELETE ANY TABLE',
                     'DROP ANY TABLE', 'ALTER ANY TABLE')
"""
_ORACLE_OWNED = "SELECT COUNT(*) FROM user_tables"
_ORACLE_GRANTED = """
SELECT COUNT(*) FROM (
  SELECT owner, table_name FROM user_tab_privs
   WHERE grantee = USER AND privilege IN ('INSERT', 'UPDATE', 'DELETE')
  UNION
  SELECT owner, table_name FROM role_tab_privs
   WHERE role IN (SELECT role FROM session_roles) AND privilege IN ('INSERT', 'UPDATE', 'DELETE')
)
"""


async def database_writes(login: DatabaseLogin, timeout: float) -> list[str]:
    """What the user could change: only catalogue queries, never a write (story S-01)."""
    if login.engine == "PostgreSQL":
        import asyncpg

        conn = await asyncpg.connect(
            host=login.host,
            port=login.port,
            database=login.database or None,
            user=login.username,
            password=login.password,
            timeout=timeout,
            server_settings={"default_transaction_read_only": "on"},
        )
        try:
            row = await conn.fetchrow(_PG_WRITES)
        finally:
            await conn.close()
        found: list[str] = []
        if row and row["superuser"]:
            found.append("is a superuser")
        if row and row["writable"]:
            found.append(f"can change {row['writable']} tables")
        return found
    if login.engine == "Oracle":
        import oracledb

        oracle = await oracledb.connect_async(
            user=login.username,
            password=login.password,
            dsn=f"{login.host}:{login.port}/{login.database}",
            tcp_connect_timeout=timeout,
        )
        try:
            with oracle.cursor() as cursor:
                await cursor.execute(_ORACLE_ANY)
                anys = [str(r[0]) for r in await cursor.fetchall()]
                await cursor.execute(_ORACLE_OWNED)
                owned = int((await cursor.fetchone() or (0,))[0])
                await cursor.execute(_ORACLE_GRANTED)
                granted = int((await cursor.fetchone() or (0,))[0])
        finally:
            await oracle.close()
        found = [f"has {p}" for p in anys]
        if owned:
            found.append(f"owns {owned} tables")
        if granted:
            found.append(f"can change {granted} tables it was granted")
        return found
    raise ValueError(f"{login.engine} has no read-only check yet")


@dataclass(frozen=True)
class KafkaGroup:
    brokers: list[str]
    group: str
    security: str
    username: str
    password: str


# The group's total lag, in messages; raises on any failure.
LagCheck = Callable[[KafkaGroup, float], Awaitable[int]]


def _kafka_auth(group: KafkaGroup) -> dict[str, Any]:
    if group.security == "Plaintext":
        return {}
    return {
        "security_protocol": "SASL_SSL",
        "sasl_mechanism": "SCRAM-SHA-512" if "SCRAM" in group.security else "PLAIN",
        "sasl_plain_username": group.username,
        "sasl_plain_password": group.password,
        "ssl_context": ssl.create_default_context(),
    }


async def consumer_lag(group: KafkaGroup, timeout: float) -> int:
    from aiokafka import AIOKafkaConsumer
    from aiokafka.admin import AIOKafkaAdminClient

    auth = _kafka_auth(group)
    admin = AIOKafkaAdminClient(
        bootstrap_servers=group.brokers, request_timeout_ms=int(timeout * 1000), **auth
    )
    await admin.start()
    try:
        committed = await admin.list_consumer_group_offsets(group.group)
    finally:
        await admin.close()
    if not committed:
        raise LookupError(f"the consumer group {group.group} has no committed offsets")
    consumer = AIOKafkaConsumer(
        bootstrap_servers=group.brokers, request_timeout_ms=int(timeout * 1000), **auth
    )
    await consumer.start()
    try:
        ends = await consumer.end_offsets(list(committed))
    finally:
        await consumer.stop()
    return int(sum(max(ends[tp] - meta.offset, 0) for tp, meta in committed.items()))
