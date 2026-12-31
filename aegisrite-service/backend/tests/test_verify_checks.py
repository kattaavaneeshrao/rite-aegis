"""Verify's three checks (Aegis v2 B6): the pure judgements, and the reads against PostgreSQL
(timeline repeats, the System Map's probes, database samples). A check with no data is "not
applicable", never a failure.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.integrations.db_monitor import DbThresholds
from app.models.db_sample import DbSample
from app.models.incident import Incident
from app.models.product import Environment, Product
from app.models.system_map import ComponentProbe, MapVersion
from app.verify.checks import (
    ProbeFacts,
    SampleFacts,
    database_check,
    minutes_text,
    passed,
    pending_checks,
    probe_check,
    rule_quiet_check,
    run_checks,
)
from tests.incident_helpers import raise_incident
from tests.test_diagnose_scope import BODY, pack
from tests.verify_helpers import activities, repeat, start, verifiable

NOW = datetime(2026, 10, 30, 10, 0, tzinfo=UTC)
T = DbThresholds()

# --- the judgements, no database ---


def test_the_window_is_said_the_way_people_say_it() -> None:
    assert minutes_text(600) == "10 minutes"
    assert minutes_text(60) == "1 minute"
    assert minutes_text(90) == "90 seconds"
    assert minutes_text(7) == "7 seconds"


def test_a_rule_that_stayed_quiet_passes_and_one_that_fired_again_fails() -> None:
    quiet = rule_quiet_check(
        rule="F01", entity="STG", window_seconds=600, repeats=0, latest_at=None
    )
    assert (quiet.kind, quiet.status) == ("rule_quiet", "ok")
    assert "10 minutes" in quiet.detail
    fired = rule_quiet_check(rule="F01", entity="STG", window_seconds=600, repeats=3, latest_at=NOW)
    assert fired.status == "failed"
    assert "3 times" in fired.detail and "10:00:00 UTC" in fired.detail
    once = rule_quiet_check(rule="F01", entity="STG", window_seconds=600, repeats=1, latest_at=None)
    assert "once" in once.detail


def probe(**changes: Any) -> ProbeFacts:
    fields: dict[str, Any] = {
        "ok": True,
        "detail": "HTTP 200",
        "failures": 0,
        "failing_since": None,
        "checked_at": NOW,
        "latency_ms": 80,
    }
    return ProbeFacts(**(fields | changes))


def test_a_probe_that_answers_after_the_window_opened_passes() -> None:
    check = probe_check("UI", probe(), NOW - timedelta(minutes=1))
    assert (check.kind, check.status) == ("probe", "ok")
    assert "UI answers" in check.detail and "HTTP 200" in check.detail


def test_a_probe_that_still_fails_fails_the_check() -> None:
    failing = probe(
        ok=False,
        detail="connection refused",
        failures=4,
        failing_since=NOW - timedelta(minutes=6),
    )
    check = probe_check("UI", failing, NOW - timedelta(minutes=1))
    assert check.status == "failed"
    assert "not answering since 09:54 UTC" in check.detail and "4 failed probes" in check.detail


@pytest.mark.parametrize(
    ("name", "facts"),
    [
        (None, None),  # the incident belongs to no box
        ("UI", None),  # a box with no address to probe
        ("UI", probe(checked_at=NOW - timedelta(minutes=5))),  # older than the window
    ],
)
def test_a_probe_with_no_data_since_the_window_opened_is_not_applicable(
    name: str | None, facts: ProbeFacts | None
) -> None:
    check = probe_check(name, facts, NOW - timedelta(minutes=1))
    assert check.status == "not_applicable"
    # Even a result that said it was failing, when it is from before the window: no data now.
    stale_failure = probe(ok=False, failures=9, checked_at=NOW - timedelta(minutes=5))
    assert probe_check("UI", stale_failure, NOW - timedelta(minutes=1)).status == "not_applicable"


def sample(**changes: Any) -> SampleFacts:
    fields: dict[str, Any] = {
        "at": NOW,
        "ok": True,
        "connect_ms": 20,
        "query_ms": 30,
        "sessions_used": 10,
        "sessions_max": 100,
        "detail": None,
    }
    return SampleFacts(**(fields | changes))


def test_a_database_within_its_baseline_passes() -> None:
    check = database_check("DB", sample(), 60, T, NOW - timedelta(minutes=1))
    assert (check.kind, check.status, check.name) == ("database", "ok", "Database DB")
    assert "answered in 50 ms (usual 60 ms)" in check.detail
    assert "10% of its sessions" in check.detail


def test_a_database_with_no_usual_yet_still_passes_when_it_answers() -> None:
    check = database_check("DB", sample(), None, T, NOW - timedelta(minutes=1))
    assert check.status == "ok" and "no usual learned yet" in check.detail


@pytest.mark.parametrize(
    ("facts", "words"),
    [
        (sample(connect_ms=400, query_ms=400), "slower than usual (about 13 times)"),
        (sample(sessions_used=95), "most of its connections"),
        (sample(ok=False, detail="timed out"), "not answering: timed out"),
    ],
)
def test_a_database_still_slow_full_or_down_fails(facts: SampleFacts, words: str) -> None:
    check = database_check("DB", facts, 60, T, NOW - timedelta(minutes=1))
    assert check.status == "failed" and words in check.detail


def test_a_database_with_no_sample_since_the_window_opened_is_not_applicable() -> None:
    assert database_check("DB", None, 60, T, NOW).status == "not_applicable"
    stale = sample(at=NOW - timedelta(minutes=5), connect_ms=900, query_ms=900)
    check = database_check("DB", stale, 60, T, NOW - timedelta(minutes=1))
    assert check.status == "not_applicable"


def test_the_verdict_is_that_no_check_failed() -> None:
    ok = rule_quiet_check(rule="F", entity="E", window_seconds=60, repeats=0, latest_at=None)
    none = probe_check(None, None, NOW)
    bad = rule_quiet_check(rule="F", entity="E", window_seconds=60, repeats=2, latest_at=NOW)
    assert passed([ok, none]) is True
    assert passed([none]) is True  # only checks with no data
    assert passed([ok, none, bad]) is False


# --- against PostgreSQL ---


async def environment(factory: async_sessionmaker[AsyncSession]) -> Environment:
    async with factory() as session:
        return (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()


async def with_map(factory: async_sessionmaker[AsyncSession]) -> Environment:
    env = await environment(factory)
    async with factory() as session:
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body=BODY,
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Linked boxes",
            )
        )
        await session.commit()
    return env


async def api_incident(factory: async_sessionmaker[AsyncSession]) -> str:
    """An incident on the API box, which the map links to a database and a frontend."""
    incident_id, _ = await raise_incident(
        factory, rule="F01", entity="STG_O2C_ORDERS", diagnostic_pack=pack("ritesync-api")
    )
    return incident_id


async def checks_of(
    factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    *,
    since: datetime,
    start_seq: int = 1,
) -> dict[str, Any]:
    async with factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        found = await run_checks(
            session, incident, start_seq=start_seq, started_at=since, window_seconds=600
        )
    return {c.name: c for c in found}


async def probe_row(
    factory: async_sessionmaker[AsyncSession], env: Environment, box: str, **changes: Any
) -> None:
    now = datetime.now(UTC)
    fields: dict[str, Any] = {
        "environment_id": env.id,
        "component_id": box,
        "ok": True,
        "detail": "HTTP 200",
        "latency_ms": 80,
        "failures": 0,
        "interval_seconds": 60,
        "checked_at": now,
    }
    async with factory() as session:
        session.add(ComponentProbe(**(fields | changes)))
        await session.commit()


async def samples(
    factory: async_sessionmaker[AsyncSession], box: str = "db", **latest: Any
) -> None:
    """A usual response of 20 ms (25 samples a day ago), then the latest sample."""
    now = datetime.now(UTC)
    async with factory() as session:
        for n in range(25):
            session.add(
                DbSample(
                    product="RITESYNC",
                    environment="LOCAL_STACK",
                    component_id=box,
                    at=now - timedelta(hours=24, minutes=n),
                    ok=True,
                    connect_ms=10,
                    query_ms=10,
                    sessions_used=5,
                    sessions_max=100,
                )
            )
        fields: dict[str, Any] = {
            "at": now,
            "ok": True,
            "connect_ms": 10,
            "query_ms": 10,
            "sessions_used": 5,
            "sessions_max": 100,
        }
        session.add(
            DbSample(
                product="RITESYNC", environment="LOCAL_STACK", component_id=box, **(fields | latest)
            )
        )
        await session.commit()


async def test_repeats_after_the_window_opened_fail_the_rule_check_and_earlier_ones_do_not(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    await repeat(session_factory, incident_id)  # before the window: timeline entry 2
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)  # VERIFY_STARTED is entry 3
    since = datetime.now(UTC) - timedelta(seconds=30)
    quiet = (await checks_of(session_factory, incident_id, since=since, start_seq=3))[
        "Rule F01 stayed quiet on STG_O2C_ORDERS"
    ]
    assert quiet.status == "ok"
    await repeat(session_factory, incident_id)
    await repeat(session_factory, incident_id)
    fired = (await checks_of(session_factory, incident_id, since=since, start_seq=3))[
        "Rule F01 stayed quiet on STG_O2C_ORDERS"
    ]
    assert fired.status == "failed" and "2 times" in fired.detail
    assert started.attempt == 1


async def test_the_pending_checks_name_what_will_be_run(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await with_map(session_factory)
    incident_id = await api_incident(session_factory)
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        pending = await pending_checks(session, incident, window_seconds=600)
    assert [(c.kind, c.name, c.status) for c in pending] == [
        ("rule_quiet", "Rule F01 stayed quiet on STG_O2C_ORDERS", "pending"),
        ("probe", "Probe of API", "pending"),
        ("database", "Database DB", "pending"),
    ]
    assert "10 minutes" in pending[0].detail


async def test_the_probe_of_the_incidents_box_is_read_from_the_latest_result(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    env = await with_map(session_factory)
    incident_id = await api_incident(session_factory)
    since = datetime.now(UTC) - timedelta(seconds=30)

    none_yet = (await checks_of(session_factory, incident_id, since=since))["Probe of API"]
    assert none_yet.status == "not_applicable"

    await probe_row(session_factory, env, "api")
    answering = (await checks_of(session_factory, incident_id, since=since))["Probe of API"]
    assert answering.status == "ok" and "HTTP 200" in answering.detail

    async with session_factory() as session:
        row = (await session.execute(select(ComponentProbe))).scalar_one()
        row.ok, row.failures, row.detail = False, 3, "connection refused"
        row.failing_since = datetime.now(UTC) - timedelta(minutes=2)
        await session.commit()
    failing = (await checks_of(session_factory, incident_id, since=since))["Probe of API"]
    assert failing.status == "failed" and "connection refused" in failing.detail

    async with session_factory() as session:
        row = (await session.execute(select(ComponentProbe))).scalar_one()
        row.checked_at = datetime.now(UTC) - timedelta(hours=1)
        await session.commit()
    stale = (await checks_of(session_factory, incident_id, since=since))["Probe of API"]
    assert stale.status == "not_applicable"


async def test_a_linked_database_is_judged_by_its_latest_sample_against_its_usual(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await with_map(session_factory)
    incident_id = await api_incident(session_factory)
    since = datetime.now(UTC) - timedelta(seconds=30)

    unsampled = (await checks_of(session_factory, incident_id, since=since))["Database DB"]
    assert unsampled.status == "not_applicable"

    await samples(session_factory)
    healthy = (await checks_of(session_factory, incident_id, since=since))["Database DB"]
    assert healthy.status == "ok" and "usual 20 ms" in healthy.detail


async def test_a_database_that_is_still_slow_or_full_fails_the_check(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await with_map(session_factory)
    incident_id = await api_incident(session_factory)
    since = datetime.now(UTC) - timedelta(seconds=30)
    await samples(session_factory, connect_ms=300, query_ms=300)
    slow = (await checks_of(session_factory, incident_id, since=since))["Database DB"]
    assert slow.status == "failed" and "slower than usual" in slow.detail


async def test_an_incident_on_no_box_has_only_the_rule_check_and_an_unprobed_box(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    found = await checks_of(
        session_factory, incident_id, since=datetime.now(UTC) - timedelta(seconds=30)
    )
    assert [c.kind for c in found.values()] == ["rule_quiet", "probe"]
    assert found["Probe of the incident's box"].status == "not_applicable"
