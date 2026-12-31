"""The recorded cases (tests/replay_cases.py): each reproduces its outcome on the real path,
ingest -> pre-filter, with the real F01 rule from the knowledge-base catalog."""

import re
from datetime import UTC, datetime
from typing import Any

import pytest

from app.schemas.rule_detection import RuleDetection
from app.services.packs import PACKS_DIR, read_pack
from app.signals.ingest import Ingest, Normalised, SeenIds
from app.signals.mapping import load_mapping
from app.signals.prefilter import CompiledRule, PreFilter
from tests import replay_cases as replay

ENV = "LOCAL_STACK"
RULES = [
    CompiledRule("RITESYNC", r["code"], RuleDetection.model_validate(r["detection"]))
    for r in read_pack(PACKS_DIR / "ritesync").rules
]
CASES = ("f01", "unknown-anomaly", "noise", "clean-day")
NOW = datetime(2026, 10, 15, 8, 0, tzinfo=UTC)


def run_case(case: str) -> list[Any]:
    events = replay.as_replay(
        replay.read_fixture(replay.fixture_path("RITESYNC", case)),
        environment=ENV,
        start=NOW,
        run="test",
        case=case,
    )
    mapping = {"RITESYNC": load_mapping("RITESYNC")}
    ingest = Ingest(mapping, {("RITESYNC", ENV)}, SeenIds(600))
    prefilter = PreFilter(RULES)
    candidates: list[Any] = []
    for event in events:
        outcome = ingest.process(event.to_json().encode(), topic="t", partition=0, offset=0)
        assert isinstance(outcome, Normalised), outcome
        candidates += prefilter.observe(outcome.event)
    return candidates


def test_the_f01_case_raises_one_f01_candidate() -> None:
    [candidate] = run_case("f01")
    assert (candidate.rule_code, candidate.match, candidate.entity) == (
        "F01",
        "full",
        "STG_O2C_ORDERS",
    )
    assert candidate.environment == ENV
    assert "502 Bad Gateway" in candidate.evidence[-1].line


@pytest.mark.parametrize("case", ["clean-day", "noise", "unknown-anomaly"])
def test_cases_without_a_known_fault_raise_no_rule_candidate(case: str) -> None:
    # Unknown anomalies are for the rule-free checks (story 07), not the pre-filter.
    assert run_case(case) == []


@pytest.mark.parametrize("case", CASES)
def test_committed_cases_are_redacted(case: str) -> None:
    events = replay.read_fixture(replay.fixture_path("RITESYNC", case))
    assert events, f"{case} is empty"
    for event in events:
        assert event.redaction_version, f"{case} has an unredacted line: {event.id}"
        text = str(event.data)
        assert not re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), f"{case} keeps an IP address"


def test_a_case_is_new_each_time_and_keeps_the_spacing() -> None:
    original = replay.read_fixture(replay.fixture_path("RITESYNC", "f01"))
    first = replay.as_replay(original, environment=ENV, start=NOW, run="a", case="f01")
    second = replay.as_replay(original, environment=ENV, start=NOW, run="b", case="f01")
    assert {e.id for e in first}.isdisjoint(e.id for e in second)
    assert {e.id for e in first}.isdisjoint(e.id for e in original)
    assert first[0].time == NOW
    assert [e.time - first[0].time for e in first] == [
        e.time - original[0].time for e in sorted(original, key=lambda e: e.time)
    ]
    assert {e.environment for e in first} == {ENV}
    assert first[0].data["ts_ns"] == str(int(NOW.timestamp() * 1_000_000_000))
