"""The console's System Health APIs (console plan C2 to C5): recent lines first.

Lines come from the recorded cases (tests/replay_cases.py), through ingest and the pre-filter's
handler, as the signals service writes them; the API reads what was saved.
"""

from datetime import UTC, datetime, timedelta

import pytest
from aegis_connector.events import SignalEvent
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.signal_state import LogTemplateCount, SignalLine
from app.services.system_health import (
    HourRow,
    Pattern,
    component_service,
    patterns,
    source_service,
    table_status,
)
from app.signals import service
from app.signals.anomaly import AnomalyChecks
from app.signals.anomaly.freshness import FreshnessConfig, FreshnessTable
from app.signals.anomaly.store import save_last_loads, save_source_states, save_template_counts
from app.signals.anomaly.templates import ERROR_LEVELS, HourCount, hour_of
from app.signals.lines import LineBuffer, line_row, prune_lines, save_lines
from app.signals.prefilter import PreFilter
from tests.helpers import auth_headers
from tests.test_anomaly_checks import CONFIG
from tests.test_signals_service import REPLAY_ENV, RULES, normalised_records

NOW = datetime(2026, 10, 17, 12, 30, tzinfo=UTC)
HOUR = timedelta(hours=1)


def f01_events() -> list[SignalEvent]:
    return [SignalEvent.model_validate_json(r.value) for r in normalised_records("f01")]


def hour_row(template_id: str, hours_ago: int, count: int) -> HourRow:
    return HourRow(
        "loader", template_id, hour_of(NOW) - hours_ago * HOUR, f"T {template_id}", count
    )


def judged(
    rows: list[HourRow], first_seen: dict[tuple[str, str], datetime] | None = None
) -> list[Pattern]:
    return patterns(
        rows,
        now=NOW,
        first_seen=first_seen or {},
        new_within=timedelta(hours=24),
        rise_factor=3.0,
    )


# --- No database ---


def test_a_line_row_is_the_redacted_line_with_what_identifies_it() -> None:
    error = next(e for e in f01_events() if (e.level or "").lower() == "error")
    row = line_row(error)

    assert row["id"] == error.id
    assert (row["product"], row["environment"], row["level"]) == ("RITESYNC", REPLAY_ENV, "error")
    assert "502" in row["text"]
    assert row["entity"] == "STG_O2C_ORDERS"


def test_the_buffer_drops_the_oldest_when_full_and_keeps_a_failed_write_in_front() -> None:
    events = f01_events()
    lines = LineBuffer(capacity=3)
    for event in events:  # four lines into room for three
        lines.add(event)
    assert (len(lines), lines.dropped) == (3, 1)

    taken = lines.take()
    lines.add(events[0])
    lines.put_back(taken)  # the write failed: its lines go back in front of the newer one
    assert [row["id"] for row in lines.take()] == [
        *[row["id"] for row in taken][1:],
        events[0].id,
    ]


def test_the_prefilter_hands_every_line_to_the_buffer() -> None:
    lines = LineBuffer(capacity=100)
    prefilter = PreFilter(RULES)
    anomalies = AnomalyChecks.create(CONFIG, {})
    handle = service._prefilter_handler(prefilter, anomalies, lines)

    records = normalised_records("f01")
    for record in records:
        handle(record)

    assert len(lines) == len(records) == 4


def test_error_templates_are_counted_per_hour_and_old_hours_forgotten_once_saved() -> None:
    anomalies = AnomalyChecks.create(CONFIG, {})
    events = f01_events()
    for event in events:
        anomalies.observe(event)

    templates = anomalies.templates
    errors = [e for e in events if e.level in ERROR_LEVELS]
    assert sum(c.count for c in templates.hourly.values()) == len(errors) > 0
    assert all(c.dirty for _, c in templates.dirty_hours())

    for _, count in templates.dirty_hours():
        count.dirty = False
    templates.forget_hours_before(max(e.time for e in events) + timedelta(hours=3))
    assert templates.hourly == {}


def test_a_template_first_seen_today_is_new() -> None:
    [pattern] = judged([hour_row("a", 0, 4)])
    assert (pattern.status, pattern.last_hour, pattern.last_24h, pattern.normal_24h) == (
        "NEW",
        4,
        4,
        None,
    )


def test_a_template_well_over_its_normal_day_is_rising_and_others_are_the_same() -> None:
    old = NOW - timedelta(days=5)
    history = [hour_row(t, 24 * d + 30, 6) for t in ("up", "same") for d in range(6)]
    rows = [*history, hour_row("up", 2, 20), hour_row("same", 2, 7), hour_row("quiet", 30, 9)]
    found = judged(rows, {("loader", t): old for t in ("up", "same", "quiet")})

    assert [(p.template_id, p.status) for p in found] == [("up", "UP"), ("same", "SAME")]
    assert found[0].normal_24h == 6.0  # 36 lines over the 6 days before


def test_with_no_history_nothing_is_called_rising() -> None:
    [pattern] = judged([hour_row("a", 1, 500)], {("loader", "a"): NOW - timedelta(days=3)})
    assert (pattern.status, pattern.normal_24h) == ("SAME", None)


@pytest.mark.parametrize(
    ("minutes_ago", "status", "late"),
    [(None, "waiting", None), (30, "on_time", None), (70, "late", None), (100, "overdue", 10)],
)
def test_a_tables_freshness_is_judged_against_its_interval_and_grace(
    minutes_ago: int | None, status: str, late: int | None
) -> None:
    last = NOW - timedelta(minutes=minutes_ago) if minutes_ago is not None else None
    judged_table = table_status("STG_ITEMS", 60, 30, last, NOW)
    assert (judged_table.status, judged_table.late_minutes) == (status, late)


def test_a_source_nobody_has_reported_on_lately_is_unknown_not_up() -> None:
    fresh = source_service("DEV", "running", NOW - timedelta(seconds=20), NOW, None, NOW)
    stale = source_service("DEV", "running", NOW - timedelta(minutes=5), NOW, None, NOW)
    down = source_service("DEV", "failed", NOW, None, "the token was rejected", NOW)
    assert [s.state for s in (fresh, stale, down)] == ["up", "unknown", "down"]
    assert down.detail == "the token was rejected"


def test_a_source_waiting_for_its_log_mapping_is_unknown_not_down() -> None:
    reason = "PWP has no log mapping yet; an Admin sets one under Catalog, Log mapping"
    waiting = source_service("DEV", "needs_setup", NOW, None, reason, NOW)
    assert (waiting.state, waiting.detail) == ("unknown", reason)


def test_a_component_is_judged_from_its_own_lines() -> None:
    silence = timedelta(minutes=10)
    recent, long_ago = NOW - timedelta(minutes=1), NOW - timedelta(minutes=40)
    assert component_service("loader", recent, 50, 2, 3.0, NOW, silence).state == "errors"
    assert component_service("loader", long_ago, 0, 0, 3.0, NOW, silence).state == "silent"
    assert component_service("loader", long_ago, 0, 0, None, NOW, silence).state == "quiet"
    assert component_service("loader", recent, 50, 0, 3.0, NOW, silence).state == "logging"


def load_finished(event: SignalEvent, at: datetime) -> SignalEvent:
    """A finished load of the event's table, at `at`."""
    data = {**event.data, "attributes": {"event": "load.finished"}}
    return event.model_copy(update={"data": data, "time": at})


def test_last_loads_are_marked_saved_unless_a_newer_one_came_meanwhile() -> None:
    table = FreshnessTable(entity="STG_O2C_ORDERS", every_minutes=60, grace_minutes=0)
    anomalies = AnomalyChecks.create(CONFIG, {"RITESYNC": FreshnessConfig(tables=[table])})
    freshness = anomalies.freshness
    base = next(e for e in f01_events() if e.entity_id == "STG_O2C_ORDERS")
    key = ("RITESYNC", REPLAY_ENV, "STG_O2C_ORDERS")

    freshness.observe(load_finished(base, NOW))
    [(saved_key, at)] = freshness.unsaved()
    assert (saved_key, at) == (key, NOW)

    freshness.observe(load_finished(base, NOW + HOUR))  # a newer load while the write ran
    freshness.mark_saved(key, at)
    assert freshness.unsaved() == [(key, NOW + HOUR)]
    freshness.mark_saved(key, NOW + HOUR)
    assert freshness.unsaved() == []


# --- Against PostgreSQL ---


async def test_hourly_counts_never_go_down(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    key = ("RITESYNC", REPLAY_ENV, "loader", "abc", hour_of(NOW))
    await save_template_counts(session_factory, [(key, HourCount("T", 5))])
    # After a restart the hour is counted from zero again; the saved count stays.
    await save_template_counts(session_factory, [(key, HourCount("T generalised", 2))])
    async with session_factory() as session:
        row = (await session.execute(select(LogTemplateCount))).scalar_one()
    assert (row.count, row.template) == (5, "T generalised")


async def test_log_patterns_show_a_new_error_type(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    hour = hour_of(datetime.now(UTC))
    key = ("RITESYNC", REPLAY_ENV, "loader", "abc", hour)
    await save_template_counts(session_factory, [(key, HourCount("ORA-<NUM> invalid number", 11))])
    headers = await auth_headers(db_client)

    resp = await db_client.get(
        "/api/v1/health/patterns",
        params={"product": "RITESYNC", "environment": REPLAY_ENV},
        headers=headers,
    )

    [pattern] = resp.json()["data"]
    assert (pattern["template_id"], pattern["status"], pattern["last_24h"]) == ("abc", "NEW", 11)


async def test_freshness_says_when_nothing_is_scheduled(db_client: AsyncClient) -> None:
    # No schedule set for RiteSync (its pack's lists no tables yet: decision D1).
    headers = await auth_headers(db_client)
    resp = await db_client.get(
        "/api/v1/health/freshness",
        params={"product": "RITESYNC", "environment": REPLAY_ENV},
        headers=headers,
    )
    assert resp.json()["data"] == {"configured": False, "tables": []}


async def test_freshness_judges_each_scheduled_table_from_its_saved_last_load(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    tables = [
        {"entity": "STG_ITEMS", "every_minutes": 60, "grace_minutes": 15},
        {"entity": "STG_O2C_ORDERS", "every_minutes": 60, "grace_minutes": 15},
    ]
    admin = await auth_headers(db_client, "Admin")
    saved = await db_client.put(
        "/api/v1/products/RITESYNC/freshness",
        json={"body": {"tables": tables}, "reason": "The loads the team schedules"},
        headers=admin,
    )
    assert saved.status_code == 200, saved.text
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    key = ("RITESYNC", REPLAY_ENV, "STG_O2C_ORDERS")
    await save_last_loads(session_factory, [(key, long_ago - HOUR)])
    await save_last_loads(session_factory, [(key, long_ago)])  # newer wins
    await save_last_loads(session_factory, [(key, long_ago - 2 * HOUR)])  # older never does
    headers = await auth_headers(db_client)

    resp = await db_client.get(
        "/api/v1/health/freshness",
        params={"product": "RITESYNC", "environment": REPLAY_ENV},
        headers=headers,
    )

    data = resp.json()["data"]
    assert data["configured"] is True
    assert [(t["entity"], t["status"]) for t in data["tables"]] == [
        ("STG_O2C_ORDERS", "overdue"),
        ("STG_ITEMS", "waiting"),
    ]
    assert data["tables"][0]["late_minutes"] == 105  # 3 h after the load, 1 h 15 min allowed


async def test_services_show_the_log_source_and_each_component_from_its_lines(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    now = datetime.now(UTC)
    await save_source_states(
        session_factory,
        [
            {
                "product": "RITESYNC",
                "environment": REPLAY_ENV,
                "state": "degraded",
                "events_published": 10,
                "consecutive_failures": 2,
                "last_success_at": now - timedelta(minutes=2),
                "last_error": "Loki answered 502",
                "checked_at": now,
            }
        ],
    )
    events = [e.model_copy(update={"time": now - timedelta(minutes=1)}) for e in f01_events()]
    await save(session_factory, events)
    headers = await auth_headers(db_client)

    resp = await db_client.get(
        "/api/v1/health/services",
        params={"product": "RITESYNC", "environment": REPLAY_ENV},
        headers=headers,
    )

    [source, *components] = resp.json()["data"]
    assert (source["kind"], source["state"], source["detail"]) == (
        "log_source",
        "degraded",
        "Loki answered 502",
    )
    assert components and {c["kind"] for c in components} == {"component"}
    assert "errors" in {c["state"] for c in components}  # f01's 502 lines


async def save(
    session_factory: async_sessionmaker[AsyncSession], events: list[SignalEvent]
) -> None:
    await save_lines(session_factory, [line_row(e) for e in events])


async def test_lines_are_saved_once_and_old_ones_pruned(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    events = f01_events()
    await save(session_factory, events)
    await save(session_factory, events)  # read again after a restart: not doubled

    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(SignalLine)) == 4

    newest = max(e.time for e in events)
    assert await prune_lines(session_factory, newest) == 3
    async with session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(SignalLine)) == 1


async def test_the_log_stream_tails_then_pages_forward(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    events = f01_events()
    await save(session_factory, events[:3])
    headers = await auth_headers(db_client, "CodeOwner")
    params = {"product": "RITESYNC", "environment": REPLAY_ENV}

    tail = await db_client.get("/api/v1/health/logs", params=params | {"limit": 2}, headers=headers)
    data = tail.json()["data"]
    assert [line["id"] for line in data["lines"]] == [e.id for e in events[1:3]]
    assert data["next_after_id"] == events[2].id

    await save(session_factory, events[3:])
    newer = await db_client.get(
        "/api/v1/health/logs", params=params | {"after_id": data["next_after_id"]}, headers=headers
    )
    assert [line["id"] for line in newer.json()["data"]["lines"]] == [events[3].id]

    quiet = await db_client.get(
        "/api/v1/health/logs", params=params | {"after_id": events[3].id}, headers=headers
    )
    assert quiet.json()["data"] == {
        "lines": [],
        "next_after_id": events[3].id,
        "older_before_id": None,
        "total": None,  # the live tail doesn't count
        "kept_hours": settings.signal_lines_retention_hours,
    }


async def test_the_log_stream_reads_a_time_range_and_pages_back_through_it(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    base = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
    events = [
        e.model_copy(update={"time": base + timedelta(hours=i)})
        for i, e in enumerate(sorted(f01_events(), key=lambda e: e.id))
    ]
    await save(session_factory, events)
    headers = await auth_headers(db_client)
    params = {"product": "RITESYNC", "environment": REPLAY_ENV}

    # Like "Last 3 hours" at 12:30: the lines of 09:30 to 12:30, so not the one at 09:00.
    in_range = params | {
        "since": (base + timedelta(minutes=30)).isoformat(),
        "until": (base + timedelta(hours=3, minutes=30)).isoformat(),
    }
    page = (
        await db_client.get("/api/v1/health/logs", params=in_range | {"limit": 2}, headers=headers)
    ).json()["data"]
    assert [line["id"] for line in page["lines"]] == [events[2].id, events[3].id]
    assert page["older_before_id"] == events[2].id  # a full page: there may be older lines
    assert page["total"] == 3  # the whole range holds three lines, the page shows two

    older = (
        await db_client.get(
            "/api/v1/health/logs",
            params=in_range | {"limit": 2, "before_id": page["older_before_id"]},
            headers=headers,
        )
    ).json()["data"]
    assert [line["id"] for line in older["lines"]] == [events[1].id]
    assert older["older_before_id"] is None  # reached the start of the range
    assert older["total"] is None  # only the first page counts

    errors_only = (
        await db_client.get(
            "/api/v1/health/logs", params=in_range | {"level": "error"}, headers=headers
        )
    ).json()["data"]
    assert errors_only["total"] == len(errors_only["lines"])  # counted with the same filters


async def test_the_log_stream_refuses_a_range_that_ends_before_it_starts(
    db_client: AsyncClient,
) -> None:
    headers = await auth_headers(db_client)
    now = datetime.now(UTC)
    params = {"product": "RITESYNC", "environment": REPLAY_ENV}
    backwards = await db_client.get(
        "/api/v1/health/logs",
        params=params | {"since": now.isoformat(), "until": (now - HOUR).isoformat()},
        headers=headers,
    )
    assert (backwards.status_code, backwards.json()["error"]["code"]) == (422, "INVALID_RANGE")
    ulid = "01JC0000000000000000000000"
    both = await db_client.get(
        "/api/v1/health/logs",
        params=params | {"after_id": ulid, "before_id": ulid},
        headers=headers,
    )
    assert (both.status_code, both.json()["error"]["code"]) == (422, "INVALID_RANGE")


async def test_the_log_stream_filters_by_level_and_text(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await save(session_factory, f01_events())
    headers = await auth_headers(db_client)
    params = {"product": "RITESYNC", "environment": REPLAY_ENV}

    errors = await db_client.get(
        "/api/v1/health/logs", params=params | {"level": "error"}, headers=headers
    )
    assert {line["level"] for line in errors.json()["data"]["lines"]} == {"error"}

    # The search text is matched literally: % is not a wildcard.
    none = await db_client.get("/api/v1/health/logs", params=params | {"q": "%"}, headers=headers)
    assert none.json()["data"]["lines"] == []
    found = await db_client.get(
        "/api/v1/health/logs", params=params | {"q": "502"}, headers=headers
    )
    assert found.json()["data"]["lines"]


async def test_an_unknown_environment_is_a_404_not_an_empty_stream(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client)
    resp = await db_client.get(
        "/api/v1/health/logs",
        params={"product": "RITESYNC", "environment": "NOPE"},
        headers=headers,
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "ENVIRONMENT_NOT_FOUND")


async def test_the_log_stream_needs_a_sign_in(client: AsyncClient) -> None:
    resp = await client.get(
        "/api/v1/health/logs", params={"product": "RITESYNC", "environment": REPLAY_ENV}
    )
    assert resp.status_code == 401
