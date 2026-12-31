"""What a database is doing, for Diagnose (Aegis v2 B3): its latest sessions and its slowest
queries, read with the box's read-only user on the same connection a probe already opened.

Fixed catalogue queries only, never a user's data: PostgreSQL (`pg_stat_activity`,
`pg_stat_statements`), MySQL/MariaDB (`information_schema.PROCESSLIST`,
`performance_schema` digests), SQL Server (`sys.dm_exec_sessions`, `sys.dm_exec_query_stats`) and
Oracle (`v$session`, `v$sql`). Each part is optional: a user without the grant, or an engine
with the view switched off, gives an empty part and a plain `note` saying which, never an error
and never a failed probe.

Query text is the one place a product's data could leak in (a literal in a `WHERE`), so it is
stripped of its string and number literals, cut, and redacted before it leaves this module.
"""

import re
from dataclasses import dataclass, field
from typing import Any

from aegis_redaction import Redactor

MAX_SESSIONS = 10
MAX_SLOW_QUERIES = 5
QUERY_CHARS = 300

_redactor = Redactor()
_STRING = re.compile(r"'(?:[^']|'')*'")
# A number literal, not the `$1` of a prepared statement's parameter.
_NUMBER = re.compile(r"(?<![\w$])\d+(?:\.\d+)?\b")
_SPACE = re.compile(r"\s+")


@dataclass(frozen=True)
class DbActivity:
    """The latest sessions and slowest queries, and why a part is empty when it is."""

    sessions: list[dict[str, Any]] = field(default_factory=list)
    slow_queries: list[dict[str, Any]] = field(default_factory=list)
    note: str | None = None


def normalize_sql(text: object) -> str:
    """A query as it is kept: literals replaced by `?`, white space collapsed, redacted, cut."""
    if text is None:
        return ""
    flat = _SPACE.sub(" ", _NUMBER.sub("?", _STRING.sub("?", str(text)))).strip()
    return _redactor.redact_text(flat)[:QUERY_CHARS]


def _num(value: object, digits: int = 1) -> float | None:
    try:
        return round(float(str(value)), digits)
    except (TypeError, ValueError):
        return None


def _text(value: object, limit: int = 80) -> str | None:
    return None if value is None or str(value) == "" else str(value)[:limit]


def _joined(notes: list[str]) -> str | None:
    return "; ".join(notes) or None


def _reason(exc: Exception) -> str:
    return (str(exc).strip().splitlines() or [type(exc).__name__])[0][:120]


# --- PostgreSQL ---

_PG_SESSIONS = """
SELECT usename, application_name, state, wait_event_type, wait_event,
       EXTRACT(EPOCH FROM (now() - COALESCE(query_start, backend_start)))::float8, query
  FROM pg_stat_activity
 WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
 ORDER BY (state = 'active') DESC, COALESCE(query_start, backend_start) ASC
 LIMIT $1
"""
# This database's statements by users other than the monitor; a user that may not read the
# statistics gets `<insufficient privilege>` in place of the text, which says nothing.
_PG_SLOW = """
SELECT query, calls, mean_exec_time, total_exec_time
  FROM pg_stat_statements
 WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
   AND userid <> (SELECT oid FROM pg_roles WHERE rolname = current_user)
   AND query <> '<insufficient privilege>'
 ORDER BY mean_exec_time DESC
 LIMIT $1
"""


async def postgres_activity(conn: Any, *, can_see_sessions: bool) -> DbActivity:
    """From an asyncpg connection. `can_see_sessions` is the probe's own check (pg_monitor)."""
    notes: list[str] = []
    sessions: list[dict[str, Any]] = []
    slow: list[dict[str, Any]] = []
    if not can_see_sessions:
        notes.append(
            "sessions and query text are hidden from the read-only user: grant it pg_monitor "
            "(or pg_read_all_stats) to list them"
        )
    else:
        try:
            for row in await conn.fetch(_PG_SESSIONS, MAX_SESSIONS):
                sessions.append(
                    {
                        "user": _text(row[0]),
                        "application": _text(row[1]),
                        "state": _text(row[2]),
                        "wait": _text(" ".join(str(w) for w in (row[3], row[4]) if w)),
                        "seconds": _num(row[5]),
                        "query": normalize_sql(row[6]),
                    }
                )
        except Exception as exc:
            notes.append(f"sessions could not be read: {_reason(exc)}")
    try:
        for row in await conn.fetch(_PG_SLOW, MAX_SLOW_QUERIES):
            slow.append(
                {
                    "query": normalize_sql(row[0]),
                    "calls": int(row[1]),
                    "mean_ms": _num(row[2]),
                    "total_ms": _num(row[3]),
                }
            )
    except Exception as exc:
        notes.append(
            "slow queries are not available: pg_stat_statements is not installed or not "
            f"readable by the read-only user ({_reason(exc)})"
        )
    return DbActivity(sessions, slow, _joined(notes))


# --- MySQL / MariaDB ---

_MYSQL_SESSIONS = (
    "SELECT USER, DB, COMMAND, TIME, STATE, INFO FROM information_schema.PROCESSLIST "
    f"WHERE ID <> CONNECTION_ID() ORDER BY TIME DESC LIMIT {MAX_SESSIONS}"
)
_MYSQL_SLOW = (
    "SELECT DIGEST_TEXT, COUNT_STAR, AVG_TIMER_WAIT / 1000000000, SUM_TIMER_WAIT / 1000000000 "
    "FROM performance_schema.events_statements_summary_by_digest "
    # Not the monitor's own catalogue reads.
    "WHERE DIGEST_TEXT IS NOT NULL AND LOCATE('performance_schema', DIGEST_TEXT) = 0 "
    "AND LOCATE('information_schema', DIGEST_TEXT) = 0 "
    f"ORDER BY AVG_TIMER_WAIT DESC LIMIT {MAX_SLOW_QUERIES}"
)


async def mysql_activity(cursor: Any) -> DbActivity:
    """From an aiomysql cursor. Without the PROCESS privilege the list shows only the user's own
    sessions, so an empty list carries a note saying that."""
    notes: list[str] = []
    sessions: list[dict[str, Any]] = []
    slow: list[dict[str, Any]] = []
    try:
        await cursor.execute(_MYSQL_SESSIONS)
        for row in await cursor.fetchall():
            sessions.append(
                {
                    "user": _text(row[0]),
                    "database": _text(row[1]),
                    "state": _text(row[2]),
                    "wait": _text(row[4]),
                    "seconds": _num(row[3]),
                    "query": normalize_sql(row[5]),
                }
            )
        if not sessions:
            notes.append(
                "no other sessions are listed (grant the read-only user PROCESS on *.* to see them)"
            )
    except Exception as exc:
        notes.append(f"sessions could not be read: {_reason(exc)}")
    try:
        await cursor.execute(_MYSQL_SLOW)
        for row in await cursor.fetchall():
            slow.append(
                {
                    "query": normalize_sql(row[0]),
                    "calls": int(row[1]),
                    "mean_ms": _num(row[2]),
                    "total_ms": _num(row[3]),
                }
            )
        if not slow:
            notes.append(
                "no statements are recorded (performance_schema may be off: start the server "
                "with performance_schema=ON)"
            )
    except Exception as exc:
        notes.append(
            "slow queries are not available: performance_schema is off, or grant the read-only "
            f"user SELECT on performance_schema.* ({_reason(exc)})"
        )
    return DbActivity(sessions, slow, _joined(notes))


# --- SQL Server ---

# The row limits here and in Oracle's are MAX_SESSIONS and MAX_SLOW_QUERIES, written out so each
# query is fixed text (tests/test_db_activity.py keeps them in step).
_SQLSERVER_SESSIONS = """
SELECT TOP 10 s.login_name, s.program_name, s.status, r.wait_type,
       COALESCE(r.total_elapsed_time, 0) / 1000.0, t.text
  FROM sys.dm_exec_sessions s
  LEFT JOIN sys.dm_exec_requests r ON r.session_id = s.session_id
  LEFT JOIN sys.dm_exec_connections c ON c.session_id = s.session_id
  OUTER APPLY sys.dm_exec_sql_text(COALESCE(r.sql_handle, c.most_recent_sql_handle)) t
 WHERE s.is_user_process = 1 AND s.session_id <> @@SPID AND s.program_name <> 'SQLServerCEIP'
 ORDER BY COALESCE(r.total_elapsed_time, 0) DESC
"""
# Only statements run in a user database (id above 4): the server's own telemetry runs in master
# and is not the product's. Statements that read the server's views (the monitor's own) are left
# out too.
_SQLSERVER_SLOW = """
SELECT TOP 5 t.text, qs.execution_count,
       qs.total_elapsed_time / qs.execution_count / 1000.0, qs.total_elapsed_time / 1000.0
  FROM sys.dm_exec_query_stats qs
  CROSS APPLY sys.dm_exec_sql_text(qs.sql_handle) t
  OUTER APPLY (SELECT TRY_CONVERT(int, pa.value) AS database_id
                 FROM sys.dm_exec_plan_attributes(qs.plan_handle) pa
                WHERE pa.attribute = 'dbid') d
 WHERE qs.execution_count > 0 AND t.text NOT LIKE '%sys.dm[_]%'
   AND COALESCE(d.database_id, 5) > 4
 ORDER BY qs.total_elapsed_time / qs.execution_count DESC
"""


def sqlserver_activity(cursor: Any) -> DbActivity:
    """From a pymssql cursor; needs VIEW SERVER STATE, checked first (without it the views list
    only the caller's own session)."""
    notes: list[str] = []
    sessions: list[dict[str, Any]] = []
    slow: list[dict[str, Any]] = []
    try:
        cursor.execute("SELECT HAS_PERMS_BY_NAME(NULL, NULL, 'VIEW SERVER STATE')")
        allowed = str((cursor.fetchone() or (0,))[0]) == "1"
    except Exception:
        allowed = False
    if not allowed:
        return DbActivity(
            note="sessions and slow queries need VIEW SERVER STATE: grant it to the read-only user"
        )
    try:
        cursor.execute(_SQLSERVER_SESSIONS)
        for row in cursor.fetchall():
            sessions.append(
                {
                    "user": _text(row[0]),
                    "application": _text(row[1]),
                    "state": _text(row[2]),
                    "wait": _text(row[3]),
                    "seconds": _num(row[4]),
                    "query": normalize_sql(row[5]),
                }
            )
    except Exception as exc:
        notes.append(f"sessions could not be read: {_reason(exc)}")
    try:
        cursor.execute(_SQLSERVER_SLOW)
        for row in cursor.fetchall():
            slow.append(
                {
                    "query": normalize_sql(row[0]),
                    "calls": int(row[1]),
                    "mean_ms": _num(row[2]),
                    "total_ms": _num(row[3]),
                }
            )
    except Exception as exc:
        notes.append(f"slow queries could not be read: {_reason(exc)}")
    return DbActivity(sessions, slow, _joined(notes))


# --- Oracle ---

_ORACLE_SESSIONS = """
SELECT s.username, s.program, s.status, s.wait_class, s.last_call_et, q.sql_text
  FROM v$session s LEFT JOIN v$sql q ON q.sql_id = s.sql_id AND q.child_number = s.sql_child_number
 WHERE s.type = 'USER' AND s.username IS NOT NULL AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
 ORDER BY s.last_call_et DESC FETCH FIRST 10 ROWS ONLY
"""
# The same without the statement text, for a user that may read v$session but not v$sql.
_ORACLE_SESSIONS_PLAIN = """
SELECT s.username, s.program, s.status, s.wait_class, s.last_call_et, NULL
  FROM v$session s
 WHERE s.type = 'USER' AND s.username IS NOT NULL AND s.sid <> SYS_CONTEXT('USERENV', 'SID')
 ORDER BY s.last_call_et DESC FETCH FIRST 10 ROWS ONLY
"""
# Not the database's own jobs (SYS, SYSTEM, ...) nor the monitor's own statements.
_ORACLE_SLOW = """
SELECT sql_text, executions, elapsed_time / executions / 1000, elapsed_time / 1000
  FROM v$sql
 WHERE executions > 0 AND parsing_schema_name NOT IN ('SYS', 'SYSTEM', 'DBSNMP', 'XDB', 'AUDSYS')
   AND parsing_schema_name <> SYS_CONTEXT('USERENV', 'SESSION_USER')
 ORDER BY elapsed_time / executions DESC FETCH FIRST 5 ROWS ONLY
"""


async def oracle_activity(cursor: Any) -> DbActivity:
    """From a python-oracledb cursor; the v$ views need a grant (SELECT_CATALOG_ROLE or
    SELECT on the views), said plainly when it is missing."""
    notes: list[str] = []
    sessions: list[dict[str, Any]] = []
    slow: list[dict[str, Any]] = []
    rows: list[Any] = []
    try:
        await cursor.execute(_ORACLE_SESSIONS)
        rows = list(await cursor.fetchall())
    except Exception as exc:
        # The documented grant is v$session only: list the sessions without their statements.
        try:
            await cursor.execute(_ORACLE_SESSIONS_PLAIN)
            rows = list(await cursor.fetchall())
            notes.append(
                "session statements are not readable: grant the read-only user SELECT on v$sql "
                f"({_reason(exc)})"
            )
        except Exception as plain:
            notes.append(
                "sessions are not readable: grant the read-only user SELECT on v$session "
                f"({_reason(plain)})"
            )
    for row in rows:
        sessions.append(
            {
                "user": _text(row[0]),
                "application": _text(row[1]),
                "state": _text(row[2]),
                "wait": _text(row[3]),
                "seconds": _num(row[4]),
                "query": normalize_sql(row[5]),
            }
        )
    try:
        await cursor.execute(_ORACLE_SLOW)
        for row in await cursor.fetchall():
            slow.append(
                {
                    "query": normalize_sql(row[0]),
                    "calls": int(row[1]),
                    "mean_ms": _num(row[2]),
                    "total_ms": _num(row[3]),
                }
            )
    except Exception as exc:
        notes.append(
            "slow queries are not readable: grant the read-only user SELECT on v$sql "
            f"({_reason(exc)})"
        )
    return DbActivity(sessions, slow, _joined(notes))
