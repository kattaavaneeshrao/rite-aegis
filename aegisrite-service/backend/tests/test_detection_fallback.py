"""The deterministic fallback (story 08, detection plan 7.4), and the whole path from a replayed
F01 line to the detection the intake accepts, without Kafka or Core."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.detection.activities import detection_event
from app.detection.fallback import (
    IMPACT_PRIORITY,
    fallback_plan,
    readable,
    storm_summary,
    summary,
)
from app.schemas.rule_detection import RuleDetection
from app.schemas.signals import Candidate
from app.services.packs import PACKS_DIR, read_pack
from app.signals.ingest import Ingest, Normalised, SeenIds
from app.signals.mapping import load_mapping
from app.signals.prefilter import CompiledRule, PreFilter
from tests import replay_cases as replay

T0 = datetime(2026, 10, 15, 9, 0, tzinfo=UTC)
LINE = {
    "signal_id": "01JA9Z0000000000000000000A",
    "time": T0.isoformat(),
    "level": "error",
    "component": "ritesync-loader",
    "request_id": "5004",
    "line": "ORA-04031: unable to allocate 4096 bytes of shared memory",
}
BASE: dict[str, Any] = {
    "id": "01JA9Z0000000000000000000B",
    "product": "RITESYNC",
    "environment": "DEV",
    "component": "ritesync-loader",
    "group_key": "anomaly:ritesync-loader:1",
    "first_seen": T0.isoformat(),
    "last_seen": T0.isoformat(),
    "count": 1,
    "evidence": [LINE],
    "raised_at": T0.isoformat(),
}


def candidate(**changes: Any) -> Candidate:
    return Candidate.model_validate(BASE | changes)


def rule_match(match: str) -> Candidate:
    return candidate(
        kind="rule_match",
        rule_code="F01",
        match=match,
        entity="STG_O2C_ORDERS",
        group_key="F01:STG_O2C_ORDERS",
    )


def test_an_exact_rule_match_opens_the_rules_incident() -> None:
    plan = fallback_plan(rule_match("full"), persist_minutes=10)
    assert (plan.action, plan.rule_code, plan.entity, plan.priority, plan.classification) == (
        "open",
        "F01",
        "STG_O2C_ORDERS",
        None,  # the rule's own priority
        "known_fault",
    )


def test_a_partial_rule_match_waits() -> None:
    assert fallback_plan(rule_match("partial"), persist_minutes=10).action == "pending"


def test_a_freshness_breach_opens_u01_at_once_and_high() -> None:
    breach = candidate(kind="freshness_breach", entity="INV_SUPPLY", details={"late_minutes": 5})
    plan = fallback_plan(breach, persist_minutes=10)
    assert (plan.action, plan.rule_code, plan.entity, plan.priority) == (
        "open",
        "U01",
        "INV_SUPPLY",
        "HIGH",
    )


def test_a_component_not_answering_its_probe_opens_u01_at_once_and_high() -> None:
    """Story M-07: the probe has already failed several times in a row before it is raised."""
    down = candidate(
        kind="unreachable",
        component="map/c-front",
        group_key="anomaly:map/c-front:1",
        details={
            "name": "Web app",
            "type": "frontend",
            "address": "https://app.example.com",
            "detail": "The address answered HTTP 503",
            "failures": 3,
        },
    )
    plan = fallback_plan(down, persist_minutes=10)
    assert (plan.action, plan.rule_code, plan.entity, plan.priority, plan.suspected) == (
        "open",
        "U01",
        "map-c-front",  # an entity has no '/': the intake refused "map/c-front" for ever
        "HIGH",
        False,
    )
    assert summary(down, plan) == (
        "Web app (frontend, https://app.example.com) stopped answering at "
        f"{down.first_seen:%H:%M} UTC: The address answered HTTP 503"
    )
    # The activity builds this from the plan; a bad entity failed here, and was retried for ever.
    event = detection_event(down, plan, "not deployed")
    assert event.entity == "map-c-front"


def test_a_new_error_type_opens_u01_on_first_sight_as_suspected() -> None:
    plan = fallback_plan(candidate(kind="new_error_type"), persist_minutes=10)
    assert (plan.action, plan.rule_code, plan.entity) == ("open", "U01", "ritesync-loader")
    assert (plan.priority, plan.suspected, plan.classification) == ("LOW", True, "new_anomaly")


@pytest.mark.parametrize("kind", ["rate_spike", "silence"])
def test_a_spike_or_silence_opens_u01_only_once_it_persists(kind: str) -> None:
    fresh = candidate(kind=kind)
    assert fallback_plan(fresh, persist_minutes=10).action == "pending"
    lasting = candidate(kind=kind, persisted_minutes=10)
    plan = fallback_plan(lasting, persist_minutes=10)
    assert (plan.action, plan.rule_code, plan.entity) == ("open", "U01", "ritesync-loader")
    assert plan.priority == IMPACT_PRIORITY[kind]
    assert plan.classification == "new_anomaly"


def test_priority_comes_from_impact() -> None:
    assert IMPACT_PRIORITY == {
        "freshness_breach": "HIGH",
        "unreachable": "HIGH",
        "db_pool": "HIGH",
        "db_slow": "MEDIUM",
        "rate_spike": "MEDIUM",
        "silence": "MEDIUM",
        "new_error_type": "LOW",
    }


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"kind": "new_error_type", "details": {"template": "ORA-04031: <NUM> bytes"}},
            "New error type on ritesync-loader",
        ),
        (
            {
                "kind": "rate_spike",
                "details": {"errors_per_minute": 42, "baseline_per_minute": 1.5},
            },
            "Error rate 42/min",
        ),
        ({"kind": "silence", "details": {"silent_seconds": 130}}, "has sent nothing for 130 s"),
    ],
)
def test_summaries_say_what_was_seen(changes: dict[str, Any], expected: str) -> None:
    c = candidate(**changes, persisted_minutes=10)
    text = summary(c, fallback_plan(c, persist_minutes=10))
    assert expected in text and 5 <= len(text) <= 255


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (
            '{"ts":"2026-10-22T05:52:17Z","level":"INFO","message":"Request completed"}',
            "Request completed",
        ),
        (
            '{"level":"error","message":"object [a/1_0.xdm] already exists"}',
            "ERROR: object [a/1_0.xdm] already exists",
        ),
        ("2026-10-22 ERROR plain text line", "2026-10-22 ERROR plain text line"),
        ("{not json", "{not json"),
        ('{"level":"INFO","other":1}', '{"level":"INFO","other":1}'),
    ],
)
def test_a_json_log_line_is_summarised_by_its_message(line: str, expected: str) -> None:
    assert readable(line) == expected


def test_a_detection_built_from_a_candidate_is_one_the_intake_accepts() -> None:
    c = rule_match("full")
    event = detection_event(c, fallback_plan(c, persist_minutes=10), "not deployed")
    assert (event.event_id, event.rule_id, event.entity, event.decided_by) == (
        c.id,
        "F01",
        "STG_O2C_ORDERS",
        "fallback",
    )
    assert event.candidate_ids == [c.id]
    assert event.occurred_at == T0
    assert event.evidence[0].request_id == "5004"
    assert event.reasoning is not None and "not deployed" in event.reasoning


def test_a_replayed_f01_line_becomes_an_f01_detection_without_the_model() -> None:
    """The fallback path end to end, minus Kafka and Core: replay -> ingest -> pre-filter ->
    fallback -> the detection IncidentService accepts (AC1, AC5)."""
    rules = [
        CompiledRule("RITESYNC", r["code"], RuleDetection.model_validate(r["detection"]))
        for r in read_pack(PACKS_DIR / "ritesync").rules
    ]
    events = replay.as_replay(
        replay.read_fixture(replay.fixture_path("RITESYNC", "f01")),
        environment="LOCAL_STACK",
        start=T0,
        run="t",
        case="f01",
    )
    ingest = Ingest(
        {"RITESYNC": load_mapping("RITESYNC")}, {("RITESYNC", "LOCAL_STACK")}, SeenIds(600)
    )
    prefilter = PreFilter(rules)
    raised = []
    for event in events:
        outcome = ingest.process(event.to_json().encode(), topic="t", partition=0, offset=0)
        assert isinstance(outcome, Normalised)
        raised += prefilter.observe(outcome.event)
    [c] = raised
    detection = detection_event(c, fallback_plan(c, persist_minutes=10), "not deployed")
    assert (detection.rule_id, detection.environment) == ("F01", "LOCAL_STACK")
    assert "502 Bad Gateway" in detection.summary
    # From the fault line to the decision, nothing waits on a model.
    assert c.last_seen - c.first_seen < timedelta(seconds=60)


# --- story 13: low impact opens Suspected; storms become one U02 ---


@pytest.mark.parametrize(
    ("kind", "suspected"),
    [("new_error_type", True), ("rate_spike", False), ("silence", False)],
)
def test_only_a_low_impact_anomaly_opens_as_suspected(kind: str, suspected: bool) -> None:
    plan = fallback_plan(candidate(kind=kind, persisted_minutes=10), persist_minutes=10)
    assert plan.suspected is suspected


def test_a_freshness_breach_and_a_rule_match_are_never_suspected() -> None:
    breach = candidate(kind="freshness_breach", entity="INV_SUPPLY")
    assert fallback_plan(breach, persist_minutes=10).suspected is False
    assert fallback_plan(rule_match("full"), persist_minutes=10).suspected is False


def test_a_storm_adds_the_products_u02_summary_beside_the_next_unclassified_anomaly() -> None:
    u01 = fallback_plan(candidate(kind="rate_spike", persisted_minutes=10), persist_minutes=10)
    assert storm_summary(u01, "RITESYNC", 9, storm_count=10) is None
    storm = storm_summary(u01, "RITESYNC", 10, storm_count=10)
    assert storm is not None
    assert (storm.rule_code, storm.entity, storm.priority, storm.suspected) == (
        "U02",
        "RITESYNC",
        None,  # U02's own priority: HIGH
        False,
    )
    assert "Many unknown faults on RITESYNC" in summary(candidate(kind="rate_spike"), storm)


def test_a_storm_leaves_rule_matches_and_waiting_anomalies_alone() -> None:
    known = fallback_plan(rule_match("full"), persist_minutes=10)
    waiting = fallback_plan(candidate(kind="rate_spike"), persist_minutes=10)
    assert storm_summary(known, "RITESYNC", 50, storm_count=10) is None
    assert storm_summary(waiting, "RITESYNC", 50, storm_count=10) is None


def test_a_low_impact_anomaly_reaches_the_intake_as_suspected() -> None:
    c = candidate(kind="new_error_type", persisted_minutes=10, details={"template": "x"})
    event = detection_event(c, fallback_plan(c, persist_minutes=10), "not deployed")
    assert (event.rule_id, event.priority, event.suspected) == ("U01", "LOW", True)
