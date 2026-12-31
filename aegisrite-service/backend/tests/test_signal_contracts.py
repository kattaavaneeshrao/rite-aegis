"""The Kafka contracts between signal stages (detection plan sections 5 and 6.3)."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jsonschema
import pytest
from aegis_connector.events import EventFactory, InstanceIdentity
from pydantic import ValidationError

from app.schemas.signals import (
    SCHEMA_DIR,
    Candidate,
    DeadLetter,
    anomaly_group_key,
    json_schemas,
    rule_group_key,
    topic,
)

T0 = datetime(2026, 10, 14, 8, 24, 46, tzinfo=UTC)
LINE: dict[str, Any] = {
    "signal_id": "01JA9Z0000000000000000000A",
    "time": T0.isoformat(),
    "level": "error",
    "component": "ritesync-loader",
    "request_id": "5004",
    "line": "Fusion returned 502 Bad Gateway for table INV_SUPPLY",
}
F01: dict[str, Any] = {
    "id": "01JA9Z0000000000000000000B",
    "product": "RITESYNC",
    "environment": "DEV",
    "kind": "rule_match",
    "rule_code": "F01",
    "match": "full",
    "component": "ritesync-loader",
    "entity": "INV_SUPPLY",
    "group_key": "F01:INV_SUPPLY",
    "first_seen": T0.isoformat(),
    "last_seen": T0.isoformat(),
    "count": 1,
    "evidence": [LINE],
    "raised_at": (T0 + timedelta(seconds=1)).isoformat(),
}


def test_committed_json_schemas_match_the_models() -> None:
    for name, schema in json_schemas().items():
        committed = json.loads((SCHEMA_DIR / name).read_text(encoding="utf-8"))
        assert committed == schema, f"{name} is stale: run `python -m app.schemas.signals`"


def test_a_rule_candidate_round_trips_through_its_json_schema() -> None:
    candidate = Candidate.model_validate(F01)
    payload = json.loads(candidate.model_dump_json())
    jsonschema.validate(payload, json_schemas()["candidate.v1.json"])
    assert Candidate.model_validate(payload) == candidate


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"rule_code": None}, "needs rule_code and match"),
        ({"match": None}, "needs rule_code and match"),
        ({"entity": None}, "needs the entity"),
        ({"kind": "rate_spike"}, "has no rule_code or match"),
        ({"last_seen": (T0 - timedelta(seconds=1)).isoformat()}, "before first_seen"),
        ({"evidence": []}, "at least 1"),
        ({"entity": "two words"}, "should match pattern"),
        ({"product": "ritesync"}, "should match pattern"),
        ({"rule_code": "X01"}, "should match pattern"),
        ({"unexpected": 1}, "Extra inputs"),
    ],
)
def test_malformed_candidates_are_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        Candidate.model_validate(F01 | change)


def test_a_rule_free_candidate_needs_no_rule() -> None:
    spike = Candidate.model_validate(
        F01
        | {
            "kind": "rate_spike",
            "rule_code": None,
            "match": None,
            "entity": None,
            "group_key": anomaly_group_key("ritesync-loader", T0, 30),
            "details": {"rate": 42, "baseline": 9.5},
        }
    )
    assert spike.group_key.startswith("anomaly:ritesync-loader:")


def test_the_platform_rules_are_valid_rule_codes() -> None:
    assert Candidate.model_validate(F01 | {"rule_code": "U01"}).rule_code == "U01"


def test_group_keys() -> None:
    assert rule_group_key("F01", "INV_SUPPLY") == "F01:INV_SUPPLY"
    # Same 30-minute window, same key; the next window, a new one.
    start = datetime(2026, 10, 14, 8, 0, tzinfo=UTC)
    assert anomaly_group_key("x", start, 30) == anomaly_group_key(
        "x", start + timedelta(minutes=29), 30
    )
    assert anomaly_group_key("x", start, 30) != anomaly_group_key(
        "x", start + timedelta(minutes=30), 30
    )


def test_topics_follow_kafka_init() -> None:
    assert topic("signals.norm", "RITESYNC") == "signals.norm.ritesync"


def test_a_connector_event_matches_the_envelope_schema() -> None:
    factory = EventFactory(InstanceIdentity("ritesync-dev-loki", "RITESYNC", "DEV"))
    event = factory.log(time=T0, key="k", message="hello", labels={"job": "rite-sync"})
    jsonschema.validate(json.loads(event.to_json()), json_schemas()["signal-envelope.v1.json"])


def test_a_dead_letter_keeps_what_could_not_be_parsed() -> None:
    record = DeadLetter(
        stage="ingest",
        reason="no timestamp",
        source_topic="signals.raw.ritesync",
        partition=0,
        offset=12,
        event="not json at all",
        at=T0,
    )
    jsonschema.validate(json.loads(record.model_dump_json()), json_schemas()["dlq-record.v1.json"])
