"""Database monitoring, the pure parts: a database's usual response, how a sample is judged and
how the incidents say it.

A probe of a database box measures its sign-in and a `SELECT 1` (ms) and its sessions against its
limit (app.integrations.deep_checks). From the samples of the last 7 days:

- the usual response is the median of sign-in plus query time of the answering samples, known
  once there are MIN_SAMPLES of them;
- `db_slow`: the response is DB_SLOW_FACTOR times the usual and at least DB_SLOW_MIN_EXTRA_MS
  above it, for DB_SLOW_PROBES probes in a row;
- `db_pool`: the sessions in use are DB_POOL_WARN_PCT percent or more of the limit, for
  POOL_PROBES probes in a row.

Nothing here reads a database or the clock; the functions take what they judge.
"""

import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

BASELINE_DAYS = 7
MIN_SAMPLES = 20
POOL_PROBES = 2

DbStatus = Literal["ok", "slow", "pool_high", "down", "waiting"]


@dataclass(frozen=True)
class DbThresholds:
    slow_factor: float = 3.0
    slow_min_extra_ms: int = 100
    slow_probes: int = 3
    pool_warn_pct: float = 85.0
    pool_probes: int = POOL_PROBES


def response_ms(connect_ms: int | None, query_ms: int | None) -> int | None:
    """Sign-in plus query time; None unless both were measured."""
    if connect_ms is None or query_ms is None:
        return None
    return connect_ms + query_ms


def usual_response(responses: Sequence[int], *, minimum: int = MIN_SAMPLES) -> int | None:
    """The usual response: the median of the answering samples' times, None until `minimum`."""
    if len(responses) < minimum:
        return None
    return int(round(statistics.median(responses)))


def sessions_pct(used: int | None, limit: int | None) -> float | None:
    if used is None or not limit or limit <= 0:
        return None
    return round(100.0 * used / limit, 1)


def ratio_of(response: int | None, usual: int | None) -> float | None:
    if response is None or not usual or usual <= 0:
        return None
    return round(response / usual, 1)


def is_slow(response: int | None, usual: int | None, t: DbThresholds) -> bool:
    """A response that is `slow_factor` times the usual and `slow_min_extra_ms` above it."""
    if response is None or not usual:
        return False
    return response >= t.slow_factor * usual and response >= usual + t.slow_min_extra_ms


def is_pool_high(pct: float | None, t: DbThresholds) -> bool:
    return pct is not None and pct >= t.pool_warn_pct


def judge(
    *,
    ok: bool | None,
    response: int | None,
    usual: int | None,
    pct: float | None,
    t: DbThresholds,
) -> DbStatus:
    """A database's status from its latest sample. ok is None when it has none yet."""
    if ok is None:
        return "waiting"
    if not ok:
        return "down"
    if is_pool_high(pct, t):
        return "pool_high"
    if is_slow(response, usual, t):
        return "slow"
    return "ok"


# --- what the incidents say ---


def _times(ratio: float) -> str:
    return f"about {round(ratio)} times"


def slow_text(details: Mapping[str, Any]) -> str:
    """E.g. "Oracle (RiteSync DB) answered in 410 ms, about 6 times its usual 70 ms"."""
    response, usual = int(details["response_ms"]), int(details["usual_ms"])
    ratio = response / usual if usual else details.get("ratio") or 0
    return (
        f"{details.get('engine', 'The database')} ({details.get('name', 'database')}) answered "
        f"in {response} ms, {_times(float(ratio))} its usual {usual} ms"
    )


def pool_text(details: Mapping[str, Any]) -> str:
    """E.g. "PostgreSQL (Aegis DB) is using 91 of 100 connections (91%)"."""
    used, limit = int(details["sessions_used"]), int(details["sessions_max"])
    pct = round(100 * used / limit) if limit else 0
    return (
        f"{details.get('engine', 'The database')} ({details.get('name', 'database')}) is using "
        f"{used} of {limit} connections ({pct}%)"
    )


def is_database_text(summary: str) -> bool:
    """Whether an incident's summary is one of the two above (a database check's)."""
    return (" answered in " in summary and " its usual " in summary) or (
        " is using " in summary and " connections (" in summary
    )
