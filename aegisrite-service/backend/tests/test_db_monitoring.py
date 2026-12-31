"""Database monitoring: a database's usual response, how its samples are judged, the `db_slow` and
`db_pool` candidates raised from the probe path, how they read, and what the commentary is told.
The drivers are replaced here, so no database is needed (the storage and the endpoint are tested
against PostgreSQL in test_db_health.py)."""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.detection.agent import PLATFORM_KINDS, validate
from app.detection.fallback import IMPACT_PRIORITY, fallback_plan, summary
from app.integrations.db_monitor import (
    DbThresholds,
    is_database_text,
    is_pool_high,
    is_slow,
    judge,
    pool_text,
    ratio_of,
    response_ms,
    sessions_pct,
    slow_text,
    usual_response,
)
from app.integrations.deep_checks import DatabaseLogin, DbSample
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.narratives.facts import database_facts, digest
from app.schemas.health import DatabaseRead
from app.schemas.signals import Candidate
from app.signals.probes import Probes, ProbeTarget, probe_targets

T0 = datetime(2026, 10, 23, 9, 0, tzinfo=UTC)
ENV_ID = uuid.uuid4()
T = DbThresholds()  # 3 times, 100 ms, 3 probes, 85 %


def db_target(engine: str = "Oracle", **values: Any) -> ProbeTarget:
    box = {
        "id": "ctl",
        "type": "database",
        "name": "RiteSync DB",
        "values": {
            "engine": engine,
            "host": "db.example.com",
            "port": 1521,
            "database": "RSPDB",
            "username": "aegis_ro",
            **values,
        },
    }
    [target] = probe_targets("RITESYNC", "DEV", ENV_ID, {"components": [box]})
    return target


def probes(thresholds: DbThresholds = T, usual: int | None = 70) -> tuple[Probes, ProbeTarget]:
    p = Probes(
        ConnectionTester(),
        failures_before_incident=3,
        persist_minutes=10,
        group_minutes=30,
        db=thresholds,
    )
    target = db_target()
    p.set_targets([target])
    p.set_usual({target.key: usual})
    return p, target


def sample(
    connect: int = 300, query: int = 110, used: int | None = 10, limit: int | None = 100
) -> DbSample:
    return DbSample(connect, query, used, limit)


# --- The usual response ---


def test_the_usual_response_is_the_median_and_unknown_until_20_samples() -> None:
    assert usual_response([50] * 19) is None
    assert usual_response([50] * 20) == 50
    # One bad minute doesn't move it; the median of an even count is rounded.
    assert usual_response([60] * 12 + [80] * 7 + [5000]) == 60
    assert usual_response([60, 61] * 10) == 60  # 60.5 rounds to the even 60


def test_response_ratio_and_sessions_need_what_they_divide_by() -> None:
    assert response_ms(30, 4) == 34 and response_ms(None, 4) is None
    assert ratio_of(410, 70) == 5.9 and ratio_of(410, None) is None and ratio_of(None, 70) is None
    assert sessions_pct(91, 100) == 91.0
    assert sessions_pct(None, 100) is None and sessions_pct(5, None) is None
    assert sessions_pct(5, 0) is None


# --- The thresholds ---


@pytest.mark.parametrize(
    ("response", "usual", "slow"),
    [
        (210, 70, True),  # 3 times and 140 ms over
        (209, 70, False),  # just under 3 times
        (35, 10, False),  # 3.5 times, but only 25 ms over: a quick database blinking
        (110, 10, True),  # 11 times and 100 ms over
        (500, None, False),  # no usual yet: nothing to compare with
        (None, 70, False),
    ],
)
def test_slow_is_a_multiple_of_usual_and_a_real_amount_over_it(
    response: int | None, usual: int | None, slow: bool
) -> None:
    assert is_slow(response, usual, T) is slow


def test_pool_is_high_at_the_warning_percent() -> None:
    assert is_pool_high(85.0, T) and not is_pool_high(84.9, T) and not is_pool_high(None, T)


def test_a_database_status_from_its_last_sample() -> None:
    def status(**kw: Any) -> str:
        found: dict[str, Any] = {"ok": True, "response": 60, "usual": 70, "pct": 20.0, "t": T} | kw
        return judge(**found)

    assert status(ok=None) == "waiting"
    assert status(ok=False) == "down"
    assert status() == "ok"
    assert status(response=500) == "slow"
    assert status(pct=91.0) == "pool_high"
    assert status(response=500, pct=91.0) == "pool_high"  # the connections come first
    assert status(response=None, usual=None, pct=None) == "ok"  # port-only: up is all it says


# --- Consecutive probes ---


def test_slow_needs_three_probes_in_a_row_and_a_good_one_starts_it_over() -> None:
    p, target = probes()
    slow, fine = sample(300, 110), sample(40, 20)
    raised = [
        p.record_sample(target, s, T0 + timedelta(minutes=n))
        for n, s in enumerate([slow, slow, fine, slow, slow, slow])
    ]
    assert [len(r) for r in raised] == [0, 0, 0, 0, 0, 1]
    [candidate] = raised[-1]
    assert (candidate.kind, candidate.component, candidate.count) == ("db_slow", "map/ctl", 3)
    assert candidate.first_seen == T0 + timedelta(minutes=3)
    assert candidate.details["response_ms"] == 410 and candidate.details["usual_ms"] == 70
    assert candidate.details["ratio"] == 5.9
    assert candidate.evidence[0].component == "map/ctl"
    assert candidate.evidence[0].line == (
        "Oracle (RiteSync DB) answered in 410 ms, about 6 times its usual 70 ms"
    )


def test_slow_is_raised_again_only_after_the_persist_window_and_not_without_a_usual() -> None:
    p, target = probes()
    slow = sample(300, 110)
    at = [T0 + timedelta(minutes=n) for n in range(15)]
    kinds = [[c.kind for c in p.record_sample(target, slow, t)] for t in at]
    assert kinds[2] == ["db_slow"]  # the third probe
    assert [n for n, k in enumerate(kinds) if k] == [2, 12]  # then 10 minutes on
    unknown, target = probes(usual=None)
    assert all(unknown.record_sample(target, slow, t) == [] for t in at)


def test_the_connections_need_two_probes_in_a_row() -> None:
    p, target = probes()
    high, low = sample(40, 20, used=91), sample(40, 20, used=40)
    raised = [
        p.record_sample(target, s, T0 + timedelta(minutes=n))
        for n, s in enumerate([high, low, high, high])
    ]
    assert [len(r) for r in raised] == [0, 0, 0, 1]
    [candidate] = raised[-1]
    assert candidate.kind == "db_pool" and candidate.details["sessions_pct"] == 91.0
    assert candidate.evidence[0].line == (
        "Oracle (RiteSync DB) is using 91 of 100 connections (91%)"
    )


def test_an_unknown_session_count_never_raises_and_a_failure_starts_the_runs_over() -> None:
    p, target = probes()
    nothing = sample(300, 110, None, None)
    # Slow, but the sessions are unknown (no privilege): only db_slow can be raised.
    kinds = [
        c.kind
        for n in range(3)
        for c in p.record_sample(target, nothing, T0 + timedelta(minutes=n))
    ]
    assert kinds == ["db_slow"]
    p, target = probes()
    p.record_sample(target, sample(300, 110), T0)
    p.record_sample(target, sample(300, 110), T0 + timedelta(minutes=1))
    p.record(target, ConnectionResult(False, "refused", 5), T0 + timedelta(minutes=2))
    assert p.record_sample(target, sample(300, 110), T0 + timedelta(minutes=3)) == []


def test_the_thresholds_are_the_settings() -> None:
    p, target = probes(DbThresholds(2.0, 10, 1, 50.0, 1), usual=70)
    first = p.record_sample(target, sample(100, 50, used=60), T0)
    assert sorted(c.kind for c in first) == ["db_pool", "db_slow"]  # one probe is enough here
    # Under 50 % and a quick answer: neither.
    assert p.record_sample(target, sample(10, 10, used=40), T0 + timedelta(minutes=11)) == []


# --- Through the probe ---


async def test_a_probe_of_a_database_is_timed_and_can_raise_candidates() -> None:
    seen: list[DatabaseLogin] = []
    answers = [sample(300, 110, 91, 100)] * 3

    async def sampler(login: DatabaseLogin, timeout: float) -> DbSample:
        seen.append(login)
        return answers[len(seen) - 1]

    async def tcp(host: str, port: int) -> bytes:
        return b""

    tester = ConnectionTester(tcp=tcp, resolve=lambda host: None, sampler=sampler)
    p = Probes(tester, failures_before_incident=3, persist_minutes=10, group_minutes=30)
    target = db_target()
    p.set_targets([target])
    p.set_usual({target.key: 70})
    # The password comes from the map's secrets.
    p.set_targets([replace(target, secrets={"password": "s3cret"})])
    candidates: list[Candidate] = []
    for n in range(3):
        outcomes, found = await p.run_due(T0 + timedelta(minutes=n))
        candidates += found
    assert [login.password for login in seen] == ["s3cret"] * 3
    [outcome] = outcomes
    assert outcome.result.ok and outcome.sample == answers[0]
    assert "s3cret" not in outcome.result.detail
    assert sorted(c.kind for c in candidates) == ["db_pool", "db_slow"]


async def test_a_driver_that_cannot_load_falls_back_to_the_port_and_is_not_deep() -> None:
    async def sampler(login: DatabaseLogin, timeout: float) -> DbSample:
        raise ImportError("No module named 'pymssql'")

    async def tcp(host: str, port: int) -> bytes:
        return b""

    tester = ConnectionTester(tcp=tcp, resolve=lambda host: None, sampler=sampler)
    result, found = await tester.probe_database(db_target("SQL Server").values, {"password": "x"})
    assert result.ok and found is None and "is reachable" in result.detail


async def test_a_refused_sign_in_is_down_and_fabric_or_no_user_is_port_only() -> None:
    async def sampler(login: DatabaseLogin, timeout: float) -> DbSample:
        raise PermissionError('password authentication failed for user "aegis_ro"')

    async def tcp(host: str, port: int) -> bytes:
        return b""

    tester = ConnectionTester(tcp=tcp, resolve=lambda host: None, sampler=sampler)
    values = db_target("PostgreSQL").values
    down, found = await tester.probe_database(values, {"password": "s3cret"})
    assert not down.ok and found is None and "s3cret" not in down.detail
    assert down.detail.startswith("PostgreSQL refused aegis_ro: password authentication failed")
    for engine, user in (("Fabric", "aegis_ro"), ("PostgreSQL", "")):
        port_only, found = await tester.probe_database(
            {**values, "engine": engine, "username": user}, {"password": "x"}
        )
        assert port_only.ok and found is None


# --- How the incidents read and open ---


def candidate_for(kind: str, p: Probes, target: ProbeTarget, s: DbSample) -> Candidate:
    found: list[Candidate] = []
    for n in range(3):
        found += [
            c for c in p.record_sample(target, s, T0 + timedelta(minutes=n)) if c.kind == kind
        ]
    return found[0]


def test_summaries_are_plain() -> None:
    assert (
        slow_text({"engine": "Oracle", "name": "RiteSync DB", "response_ms": 410, "usual_ms": 70})
        == "Oracle (RiteSync DB) answered in 410 ms, about 6 times its usual 70 ms"
    )
    assert (
        pool_text(
            {"engine": "PostgreSQL", "name": "Aegis DB", "sessions_used": 91, "sessions_max": 100}
        )
        == "PostgreSQL (Aegis DB) is using 91 of 100 connections (91%)"
    )
    assert is_database_text("Oracle (X) answered in 410 ms, about 6 times its usual 70 ms")
    assert is_database_text("PostgreSQL (X) is using 91 of 100 connections (91%)")
    assert not is_database_text("Web isn't answering: The address answered HTTP 503")


def test_the_two_kinds_open_at_once_with_their_priority_and_their_summary() -> None:
    for kind, priority, text in (
        ("db_slow", "MEDIUM", "answered in 410 ms, about 6 times its usual 70 ms"),
        ("db_pool", "HIGH", "is using 91 of 100 connections (91%)"),
    ):
        p, target = probes()
        found = candidate_for(kind, p, target, sample(300, 110, 91, 100))
        plan = fallback_plan(found, persist_minutes=10)
        assert (plan.action, plan.rule_code, plan.entity) == ("open", "U01", "map-ctl")
        assert plan.priority == priority == IMPACT_PRIORITY[kind]
        assert (plan.classification, plan.suspected) == ("new_anomaly", False)
        assert text in summary(found, plan)
        assert kind in PLATFORM_KINDS
        # A known fault can't be claimed for them, as for a box that stopped answering.
        problem = validate({"outcome": "known_fault", "rule_code": "F01"}, found, {"F01": "x"})
        assert problem is not None and "use new_anomaly" in problem


# --- What the commentary is told ---


def read(status: str, **kw: Any) -> DatabaseRead:
    base: dict[str, Any] = {
        "id": "ctl",
        "name": "RiteSync DB",
        "engine": "Oracle",
        "deep": True,
        "status": status,
        "last_at": T0,
        "connect_ms": 30,
        "query_ms": 5,
        "response_ms": 35,
        "usual_ms": 40,
        "ratio": 0.9,
        "sessions_used": 10,
        "sessions_max": 100,
        "sessions_pct": 10.0,
        "detail": None,
        "series": [],
    }
    return DatabaseRead.model_validate(base | kw)


def test_the_databases_are_facts_with_a_status() -> None:
    [fact] = database_facts([read("slow", response_ms=500, usual_ms=70, ratio=7.1)])
    assert fact == {
        "name": "RiteSync DB",
        "engine": "Oracle",
        "status": "slow",
        "response_ms": 500,
        "usual_ms": 70,
        "ratio": 7.1,
        "sessions_pct": 10.0,
    }


def test_the_digest_follows_a_databases_status_not_its_jitter() -> None:
    def facts(*reads: DatabaseRead) -> dict[str, Any]:
        return {"product": "RITESYNC", "databases": database_facts(reads)}

    calm = digest(facts(read("ok")))
    jitter = read("ok", response_ms=52, usual_ms=41, ratio=1.3, sessions_pct=12.5)
    assert digest(facts(jitter)) == calm
    assert digest(facts(read("slow"))) != calm
    assert digest(facts(read("pool_high"))) != calm
    assert digest(facts(read("down"))) != calm
    assert digest(facts(read("ok"), read("ok", name="Aegis DB"))) != calm
