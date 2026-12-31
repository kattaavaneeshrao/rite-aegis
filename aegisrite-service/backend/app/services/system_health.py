"""What the console's System Health page shows, worked out from what the signals service saved
(console plan C3 to C5). Pure functions here; the routes in api/v1/health.py fetch the rows.
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

PatternStatus = Literal["NEW", "UP", "SAME"]
# The day judged, and the days before it that make the normal.
WINDOW = timedelta(hours=24)
NORMAL_DAYS = 6


@dataclass(frozen=True)
class HourRow:
    component: str
    template_id: str
    hour: datetime
    template: str
    count: int


@dataclass(frozen=True)
class Pattern:
    template_id: str
    component: str
    template: str
    status: PatternStatus
    last_hour: int
    last_24h: int
    # Lines a day over the NORMAL_DAYS before; None when the environment has no history yet.
    normal_24h: float | None
    first_seen: datetime
    last_seen: datetime
    muted: bool = False


def patterns(
    rows: Iterable[HourRow],
    *,
    now: datetime,
    first_seen: Mapping[tuple[str, str], datetime],
    new_within: timedelta,
    rise_factor: float,
    muted: frozenset[tuple[str, str]] = frozenset(),
) -> list[Pattern]:
    """Each warn/error template seen in the last 24 hours, with its status:

    - NEW: first seen within `new_within` (NEW_ERROR_LOOKBACK_HOURS), as the detection check;
    - UP: at least `rise_factor` (RATE_SPIKE_FACTOR) times its normal day, and at least that
      many lines;
    - SAME: otherwise, or when there is no history to compare with (normal is None).

    New first, then rising, then the busiest."""
    this_hour = now.replace(minute=0, second=0, microsecond=0)
    window_start = this_hour - WINDOW + timedelta(hours=1)
    normal_start = window_start - timedelta(days=NORMAL_DAYS)
    by_template: dict[tuple[str, str], list[HourRow]] = defaultdict(list)
    has_history = False
    for row in rows:
        by_template[(row.component, row.template_id)].append(row)
        has_history = has_history or row.hour < window_start

    found: list[Pattern] = []
    for key, hours in by_template.items():
        recent = [h for h in hours if h.hour >= window_start]
        last_24h = sum(h.count for h in recent)
        if not last_24h:
            continue
        before = sum(h.count for h in hours if normal_start <= h.hour < window_start)
        normal = before / NORMAL_DAYS if has_history else None
        seen = first_seen.get(key) or min(h.hour for h in hours)
        if now - seen < new_within:
            status: PatternStatus = "NEW"
        elif normal is not None and last_24h >= rise_factor * max(normal, 1.0):
            status = "UP"
        else:
            status = "SAME"
        latest = max(recent, key=lambda h: h.hour)
        found.append(
            Pattern(
                template_id=key[1],
                component=key[0],
                template=latest.template,
                status=status,
                last_hour=sum(h.count for h in recent if h.hour == this_hour),
                last_24h=last_24h,
                normal_24h=round(normal, 1) if normal is not None else None,
                first_seen=seen,
                last_seen=latest.hour,
                muted=key in muted,
            )
        )
    order = {"NEW": 0, "UP": 1, "SAME": 2}
    return sorted(found, key=lambda p: (order[p.status], -p.last_24h, p.template_id))


# --- Data freshness (C4) ---

FreshnessStatus = Literal["waiting", "on_time", "late", "overdue"]


@dataclass(frozen=True)
class TableStatus:
    entity: str
    status: FreshnessStatus
    last_load_at: datetime | None
    every_minutes: int
    grace_minutes: int
    # Minutes past the grace; None unless overdue.
    late_minutes: int | None


def table_status(
    entity: str,
    every_minutes: int,
    grace_minutes: int,
    last_load_at: datetime | None,
    now: datetime,
) -> TableStatus:
    """waiting: no finished load seen yet; on_time: within its interval; late: past it but
    within its grace; overdue: past the grace too (the freshness check raises a breach)."""
    if last_load_at is None:
        return TableStatus(entity, "waiting", None, every_minutes, grace_minutes, None)
    due = last_load_at + timedelta(minutes=every_minutes)
    breach = due + timedelta(minutes=grace_minutes)
    status: FreshnessStatus = "on_time" if now < due else "late" if now < breach else "overdue"
    late = int((now - breach).total_seconds() // 60) if status == "overdue" else None
    return TableStatus(entity, status, last_load_at, every_minutes, grace_minutes, late)


# --- Services (C5) ---

ServiceState = Literal[
    "up", "starting", "degraded", "down", "unknown", "logging", "errors", "silent", "quiet"
]
# Written for a Loki that isn't read because Aegis isn't set up for its product yet (no log
# mapping). Nothing is wrong with the Loki, so it isn't down: Aegis just doesn't know yet.
SOURCE_NEEDS_SETUP = "needs_setup"
SOURCE_STATES: dict[str, ServiceState] = {
    "running": "up",
    "starting": "starting",
    "degraded": "degraded",
    "failed": "down",
    "stopped": "down",
    SOURCE_NEEDS_SETUP: "unknown",
}
# The signals service writes source states every 15 s; older than this, nobody is reporting.
SOURCE_STALE_AFTER = timedelta(minutes=1)
RECENT = timedelta(minutes=15)


@dataclass(frozen=True)
class Service:
    name: str
    kind: Literal["log_source", "component"]
    state: ServiceState
    detail: str
    last_seen_at: datetime | None


def source_service(
    environment: str,
    state: str,
    checked_at: datetime,
    last_success_at: datetime | None,
    last_error: str | None,
    now: datetime,
) -> Service:
    name = f"Log source ({environment})"
    if now - checked_at > SOURCE_STALE_AFTER:
        minutes = int((now - checked_at).total_seconds() // 60)
        detail = f"The signals service hasn't reported for {minutes} min"
        return Service(name, "log_source", "unknown", detail, last_success_at)
    mapped = SOURCE_STATES.get(state, "unknown")
    explained = mapped in ("degraded", "down") or state == SOURCE_NEEDS_SETUP
    detail = last_error if explained and last_error else f"{state}"
    return Service(name, "log_source", mapped, detail, last_success_at)


def component_service(
    component: str,
    last_line_at: datetime,
    lines_recent: int,
    errors_recent: int,
    usual_lines_per_minute: float | None,
    now: datetime,
    silence: timedelta,
) -> Service:
    """From its log lines: errors in the last 15 minutes; silent when it usually logs at least
    a line a minute this hour and hasn't for `silence` (SILENCE_SECONDS); quiet when it hasn't
    logged for 15 minutes and there's no normal to judge by; otherwise logging."""
    if errors_recent:
        state: ServiceState = "errors"
        detail = f"{errors_recent} error line(s) in the last 15 min"
    elif (
        usual_lines_per_minute is not None
        and usual_lines_per_minute >= 1
        and (now - last_line_at >= silence)
    ):
        state = "silent"
        detail = f"Usually {usual_lines_per_minute:.0f} lines a minute at this hour; none lately"
    elif not lines_recent:
        state, detail = "quiet", "No lines in the last 15 min"
    else:
        state, detail = "logging", f"{lines_recent} line(s) in the last 15 min"
    return Service(component, "component", state, detail, last_line_at)
