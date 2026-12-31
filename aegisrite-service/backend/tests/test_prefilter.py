"""The pre-filter: rule conditions over normalised signals raise candidates (story 05).

Uses the real F01 rule from the knowledge-base catalog, as the pack sync reads it.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import jsonschema
import pytest
from aegis_connector.events import EventFactory, InstanceIdentity, SignalEvent
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.schemas.rule_detection import RuleDetection
from app.schemas.signals import MAX_EVIDENCE_LINES, Candidate, json_schemas
from app.services.packs import PACKS_DIR, read_pack
from app.signals.prefilter import CompiledRule, PreFilter, load_rules

T0 = datetime(2026, 10, 14, 9, 0, tzinfo=UTC)
FACTORY = EventFactory(InstanceIdentity("ritesync-dev-loki", "RITESYNC", "DEV"))
[F01_ROW] = [r for r in read_pack(PACKS_DIR / "ritesync").rules if r["code"] == "F01"]
F01 = CompiledRule("RITESYNC", "F01", RuleDetection.model_validate(F01_ROW["detection"]))


def line(
    message: str,
    *,
    at: datetime = T0,
    level: str | None = "error",
    entity: str | None = None,
    labels: dict[str, str] | None = None,
    attributes: dict[str, str] | None = None,
) -> SignalEvent:
    event = FACTORY.log(time=at, key=f"{message}|{at.isoformat()}", message=message, labels=labels)
    data: dict[str, Any] = dict(event.data)
    if attributes:
        data["attributes"] = attributes
    return event.model_copy(
        update={
            "level": level,
            "entity_id": entity,
            "component_instance_id": "ritesync-loader",
            "request_id": "5004",
            "data": data,
        }
    )


def rule(code: str = "F99", **detection: Any) -> CompiledRule:
    block = {
        "grouping_window_seconds": 900,
        "entity": "entity_id",
        "match": {"level": ["error"], "message_regex": "boom"},
    } | detection
    return CompiledRule("RITESYNC", code, RuleDetection.model_validate(block))


BIP_502 = "Fusion returned 502 Bad Gateway for table INV_SUPPLY"


def test_an_f01_line_raises_a_full_candidate_with_its_evidence() -> None:
    [candidate] = PreFilter([F01]).observe(line(BIP_502))
    assert (candidate.kind, candidate.rule_code, candidate.match) == ("rule_match", "F01", "full")
    assert (candidate.entity, candidate.group_key) == ("INV_SUPPLY", "F01:INV_SUPPLY")
    assert (candidate.product, candidate.environment, candidate.count) == ("RITESYNC", "DEV", 1)
    [evidence] = candidate.evidence
    assert (evidence.line, evidence.request_id, evidence.component) == (
        BIP_502,
        "5004",
        "ritesync-loader",
    )
    # The candidate is valid against its published contract.
    contract = json_schemas()["candidate.v1.json"]
    jsonschema.validate(json.loads(candidate.model_dump_json()), contract)


def test_the_labelled_entity_wins_over_the_line() -> None:
    [candidate] = PreFilter([F01]).observe(line(BIP_502, entity="STG_LABELLED"))
    assert candidate.entity == "STG_LABELLED"


@pytest.mark.parametrize(
    "event",
    [
        line("loaded 812 rows into table INV_SUPPLY"),  # no match
        line(BIP_502, level="warn"),  # wrong level
    ],
)
def test_lines_that_dont_meet_every_condition_raise_nothing(event: SignalEvent) -> None:
    assert PreFilter([F01]).observe(event) == []


def test_a_line_without_a_valid_entity_raises_on_its_component() -> None:
    """Review S2-03: the match isn't lost; the candidate says what it fired on instead."""
    by_level = rule(match={"level": ["error"]})
    [candidate] = PreFilter([by_level]).observe(line("boom", entity="two words"))
    assert (candidate.entity, candidate.details["entity_from"]) == ("ritesync-loader", "component")
    assert candidate.group_key == "F99:ritesync-loader"


def test_a_value_the_rules_pattern_captured_comes_before_the_component() -> None:
    by_object = rule(match={"message_regex": r"object (?P<obj>\S+\.xdm) exists"})
    [candidate] = PreFilter([by_object]).observe(line("object 2404_0.xdm exists"))
    assert (candidate.entity, candidate.details["entity_from"]) == ("2404_0.xdm", "obj")


def test_without_a_component_the_request_id_is_used_and_without_either_nothing() -> None:
    by_level = rule(match={"level": ["error"]})
    no_component = line("boom").model_copy(update={"component_instance_id": None})
    [candidate] = PreFilter([by_level]).observe(no_component)
    assert (candidate.entity, candidate.details["entity_from"]) == ("5004", "request_id")
    nothing = no_component.model_copy(update={"request_id": None})
    assert PreFilter([by_level]).observe(nothing) == []


def test_a_line_with_its_entity_says_nothing_about_where_it_came_from() -> None:
    [candidate] = PreFilter([F01]).observe(line(BIP_502))
    assert "entity_from" not in candidate.details


def test_other_products_are_not_checked() -> None:
    factory = EventFactory(InstanceIdentity("x", "OTHER", "DEV"))
    other = factory.log(time=T0, key="k", message=BIP_502)
    assert PreFilter([F01]).observe(other.model_copy(update={"level": "error"})) == []


def test_a_disabled_rule_never_fires() -> None:
    off = CompiledRule("RITESYNC", "F01", F01.detection.model_copy(update={"enabled": False}))
    prefilter = PreFilter([off])
    assert prefilter.rule_count == 0
    assert prefilter.observe(line(BIP_502)) == []


def test_a_threshold_needs_enough_lines_inside_its_window() -> None:
    prefilter = PreFilter([rule(threshold={"count": 3, "within_seconds": 60})])
    assert prefilter.observe(line("boom", entity="T1")) == []
    assert prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=70))) == []
    # The first line has left the window, so this is only the second inside it.
    assert prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=80))) == []
    [candidate] = prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=90)))
    assert candidate.count == 3 and candidate.first_seen == T0 + timedelta(seconds=70)


def test_entities_are_counted_apart() -> None:
    prefilter = PreFilter([rule(threshold={"count": 2, "within_seconds": 60})])
    assert prefilter.observe(line("boom", entity="T1")) == []
    assert prefilter.observe(line("boom", entity="T2")) == []
    assert len(prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=5)))) == 1


def test_a_fault_that_keeps_happening_raises_again_once_per_window() -> None:
    prefilter = PreFilter([F01])
    assert len(prefilter.observe(line(BIP_502))) == 1
    assert prefilter.observe(line(BIP_502, at=T0 + timedelta(seconds=30))) == []
    [again] = prefilter.observe(line(BIP_502, at=T0 + timedelta(seconds=61)))
    # The repeat carries the lines since the last candidate, for the incident's timeline.
    assert again.count == 2


def test_partial_matches_are_raised_once_per_grouping_window() -> None:
    prefilter = PreFilter([rule(threshold={"count": 3, "within_seconds": 600}, partial_after=1)])
    [partial] = prefilter.observe(line("boom", entity="T1"))
    assert partial.match == "partial"
    assert prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=10))) == []
    [full] = prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=20)))
    assert full.match == "full" and full.count == 3


def test_a_threshold_above_the_evidence_cap_still_fires() -> None:
    """A storm rule (50 in 5 minutes) counts every line; only the evidence kept is capped."""
    prefilter = PreFilter([rule(threshold={"count": 50, "within_seconds": 300}, partial_after=20)])
    raised = [
        (n + 1, candidate)
        for n in range(60)
        for candidate in prefilter.observe(
            line("boom", entity="T1", at=T0 + timedelta(seconds=4 * n))
        )
    ]
    assert [(n, c.match, c.count) for n, c in raised] == [(20, "partial", 20), (50, "full", 50)]
    full = raised[1][1]
    assert len(full.evidence) == MAX_EVIDENCE_LINES < 50
    assert full.first_seen == T0
    assert full.evidence[-1].time == T0 + timedelta(seconds=196)


def test_label_conditions_match_labels_or_mapped_attributes() -> None:
    by_code = rule(match={"labels": {"error_code": ["RS-TGT-040", "RS-TGT-001"]}})
    prefilter = PreFilter([by_code])
    from_label = line("merge failed", entity="T1", labels={"error_code": "RS-TGT-040"})
    from_json = line("merge failed", entity="T2", attributes={"error_code": "RS-TGT-001"})
    wrong = line("merge failed", entity="T3", labels={"error_code": "RS-API-040"})
    assert len(prefilter.observe(from_label)) == 1
    assert len(prefilter.observe(from_json)) == 1
    assert prefilter.observe(wrong) == []


def test_reloading_rules_drops_counts_of_rules_that_are_gone() -> None:
    prefilter = PreFilter([rule(threshold={"count": 2, "within_seconds": 60})])
    prefilter.observe(line("boom", entity="T1"))
    prefilter.set_rules([])
    prefilter.set_rules([rule(threshold={"count": 2, "within_seconds": 60})])
    # The earlier line was forgotten, so one more line is not yet two.
    assert prefilter.observe(line("boom", entity="T1", at=T0 + timedelta(seconds=1))) == []


def test_tracked_counts_stay_bounded() -> None:
    prefilter = PreFilter([rule(threshold={"count": 2, "within_seconds": 60})], max_tracked=3)
    for n in range(10):
        prefilter.observe(line("boom", entity=f"T{n}"))
    assert len(prefilter._counts) == 3


def test_candidate_ids_are_stable_for_the_same_line() -> None:
    first = PreFilter([F01]).observe(line(BIP_502))[0]
    again = PreFilter([F01]).observe(line(BIP_502))[0]
    assert first.id == again.id
    Candidate.model_validate(first.model_dump())


# ---- PostgreSQL ----------------------------------------------------------------------------


async def test_rules_load_from_the_synced_catalog(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    rules = await load_rules(session_factory, ["RITESYNC"])
    # U01 and U02 have no detection block: the rule-free checks raise them.
    # F01, the other five faults of RiteSync's error document (story 10) and F21, in code order.
    assert [r.code for r in rules] == ["F01", "F03", "F04", "F05", "F19", "F20", "F21"]
    assert rules[0].detection == F01.detection
