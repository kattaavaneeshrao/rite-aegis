"""Health of Aegis's own PostgreSQL, for the console's platform section.

Aegis's database is not part of any application's environment, so it has no System Map box:
it is read through the connection Aegis already uses (no extra login). Read-only; the answer is
kept CACHE_SECONDS so many open consoles cost one set of queries.
"""

import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.platform import AegisDatabaseRead

CACHE_SECONDS = 15.0
SLOW_ROUND_TRIP_MS = 500.0
CONNECTIONS_WARN = 0.80
CONNECTIONS_DOWN = 0.95
LONG_QUERY_SECONDS = 60.0
LONG_TRANSACTION_SECONDS = 300.0
IDLE_IN_TRANSACTION_SECONDS = 300.0

_ACTIVITY = text(
    """
    SELECT
      count(*) AS used,
      max(extract(epoch FROM now() - query_start))
        FILTER (WHERE state = 'active' AND pid <> pg_backend_pid()) AS longest_query,
      max(extract(epoch FROM now() - xact_start))
        FILTER (WHERE xact_start IS NOT NULL AND pid <> pg_backend_pid()) AS longest_xact,
      max(extract(epoch FROM now() - state_change))
        FILTER (WHERE state = 'idle in transaction') AS idle_in_xact
    FROM pg_stat_activity
    WHERE backend_type = 'client backend'
    """
)


def schema_head() -> str | None:
    """The newest migration in this build, or None if the migration files are not here."""
    folder = Path(__file__).resolve().parents[2] / "alembic"
    try:
        return ScriptDirectory(str(folder)).get_current_head()
    except Exception:
        return None


def _clock(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} seconds"
    if seconds < 5400:
        return f"{seconds / 60:.0f} minutes"
    return f"{seconds / 3600:.1f} hours"


def judge(read: AegisDatabaseRead) -> tuple[str, list[str]]:
    """Status and plain reasons from the numbers."""
    warn: list[str] = []
    down: list[str] = []
    if read.round_trip_ms is not None and read.round_trip_ms > SLOW_ROUND_TRIP_MS:
        warn.append(f"It is slow to answer ({read.round_trip_ms:.0f} ms for a simple question).")
    if read.connections_used is not None and read.connections_max:
        share = read.connections_used / read.connections_max
        sentence = f"{read.connections_used} of {read.connections_max} connections are in use"
        if share >= CONNECTIONS_DOWN:
            down.append(f"{sentence}: it is about to refuse new ones.")
        elif share >= CONNECTIONS_WARN:
            warn.append(f"{sentence}: it is getting full.")
    if read.longest_query_seconds is not None and read.longest_query_seconds > LONG_QUERY_SECONDS:
        warn.append(f"A query has been running for {_clock(read.longest_query_seconds)}.")
    longest_tx = read.longest_transaction_seconds
    if longest_tx is not None and longest_tx > LONG_TRANSACTION_SECONDS:
        warn.append(f"A transaction has been open for {_clock(longest_tx)}.")
    idle = read.oldest_idle_in_transaction_seconds
    if idle is not None and idle > IDLE_IN_TRANSACTION_SECONDS:
        warn.append(f"A connection has sat idle inside a transaction for {_clock(idle)}.")
    if read.schema_head and read.schema_current != read.schema_head:
        warn.append(
            f"The database layout is at {read.schema_current or 'an unknown version'}, "
            f"but this Aegis expects {read.schema_head}."
        )
    if down:
        return "down", down + warn
    if warn:
        return "warn", warn
    return "ok", ["Everything looks normal."]


async def read_aegis_database(session: AsyncSession) -> AegisDatabaseRead:
    """Ask the database; if it cannot answer, say it is down and why."""
    now = datetime.now(UTC).isoformat()
    try:
        started = time.perf_counter()
        await session.execute(text("SELECT 1"))
        round_trip = (time.perf_counter() - started) * 1000
        version = str(await session.scalar(text("SHOW server_version"))).split(" ")[0]
        size = await session.scalar(text("SELECT pg_database_size(current_database())"))
        limit = int(str(await session.scalar(text("SHOW max_connections"))))
        activity = (await session.execute(_ACTIVITY)).one()
        replicas = await session.scalar(text("SELECT count(*) FROM pg_stat_replication"))
        current = await session.scalar(text("SELECT version_num FROM alembic_version"))
    except Exception as exc:
        await session.rollback()
        return AegisDatabaseRead(
            status="down",
            reasons=[f"Aegis cannot read its own database ({type(exc).__name__})."],
            checked_at=now,
        )

    def seconds(value: object) -> float | None:
        return None if value is None else round(float(str(value)), 1)

    read = AegisDatabaseRead(
        status="ok",
        reasons=[],
        checked_at=now,
        round_trip_ms=round(round_trip, 1),
        version=f"PostgreSQL {version}",
        size_bytes=int(size or 0),
        connections_used=int(activity.used),
        connections_max=limit,
        longest_query_seconds=seconds(activity.longest_query),
        longest_transaction_seconds=seconds(activity.longest_xact),
        oldest_idle_in_transaction_seconds=seconds(activity.idle_in_xact),
        replicas=int(replicas or 0),
        schema_current=str(current) if current else None,
        schema_head=schema_head(),
    )
    status, reasons = judge(read)
    return read.model_copy(update={"status": status, "reasons": reasons})


class AegisDatabaseCheck:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: tuple[float, AegisDatabaseRead] | None = None

    async def __call__(self, session: AsyncSession) -> AegisDatabaseRead:
        now = self._clock()
        if self._last is not None and now - self._last[0] < CACHE_SECONDS:
            return self._last[1]
        read = await read_aegis_database(session)
        self._last = (now, read)
        return read

    def forget(self) -> None:
        self._last = None


aegis_database_check = AegisDatabaseCheck()
