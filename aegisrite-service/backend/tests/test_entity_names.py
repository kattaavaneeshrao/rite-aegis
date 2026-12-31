"""An incident's entity is a plain identifier (it becomes part of the incident's workflow id).

A box on the System Map that stops answering its probe is raised under the name `map/<box id>`.
The agent and the fallback used that name as the entity, the intake refused the slash, and the
decision was retried for ever: a box that went down never opened an incident."""

import re

import pytest

from app.detection.agent import agent_plan, validate, with_valid_entity
from app.detection.types import AgentVerdict
from app.schemas.incident import ENTITY_PATTERN, entity_name
from app.schemas.signals import Candidate
from tests.test_detection_agent import candidate as agent_candidate

VALID = re.compile(ENTITY_PATTERN)


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (("map/ritesync-ui",), "map-ritesync-ui"),
        (("RiteSync UI",), "RiteSync-UI"),
        (("AP_INVOICES_ALL",), "AP_INVOICES_ALL"),
        ((None, "", "  ", "STG_O2C_ORDERS"), "STG_O2C_ORDERS"),
        ((None, ""), "unknown"),
        ((), "unknown"),
        (("a/b c:d",), "a-b-c-d"),
    ],
)
def test_entity_names_are_plain_identifiers(given: tuple[str | None, ...], expected: str) -> None:
    assert entity_name(*given) == expected
    assert VALID.match(expected)


def test_a_very_long_name_is_cut_to_what_an_entity_allows() -> None:
    name = entity_name("x/" * 300)
    assert len(name) == 128
    assert VALID.match(name)


def box_down() -> Candidate:
    return agent_candidate(
        kind="unreachable", component="map/ritesync-ui", entity=None, rule_code=None, match=None
    )


def test_the_agent_names_a_downed_box_with_a_valid_entity() -> None:
    verdict = AgentVerdict(
        available=True,
        reason="",
        outcome="new_anomaly",
        confidence=0.9,
        reasoning="The box stopped answering its probe.",
    )
    plan = agent_plan(box_down(), verdict)
    assert plan.action == "open"
    assert plan.entity == "map-ritesync-ui"
    assert VALID.match(plan.entity or "")


def box_answer(**changes: object) -> dict[str, object]:
    candidate = box_down()
    return {
        "outcome": "new_anomaly",
        "entity": "map/ritesync-ui",
        "evidence_ids": [candidate.evidence[0].signal_id],
    } | changes


def test_the_models_name_for_a_downed_box_is_accepted_as_a_valid_entity() -> None:
    candidate = box_down()
    answer = box_answer()
    # as the model says it, the whole answer is refused and the fallback decides
    assert "not a valid" in (validate(answer, candidate, {}) or "")
    fixed = with_valid_entity(answer, candidate)
    assert fixed["entity"] == "map-ritesync-ui"
    assert validate(fixed, candidate, {}) is None


def test_an_entity_the_candidate_does_not_contain_is_still_refused() -> None:
    candidate = box_down()
    answer = with_valid_entity(box_answer(entity="other/thing"), candidate)
    assert answer["entity"] == "other/thing"
    assert validate(answer, candidate, {}) is not None


def test_a_downed_box_is_never_classified_as_a_known_fault() -> None:
    # Qwen read "The address answered HTTP 502" and answered F01 (Fusion's 502 on a table).
    candidate = box_down()
    rules = {"F01": "502 Bad Gateway on one table"}
    wrong = box_answer(outcome="known_fault", rule_code="F01")
    error = validate(with_valid_entity(wrong, candidate), candidate, rules)
    assert error is not None
    assert "new_anomaly" in error
    right = box_answer(rule_code=None)
    assert validate(with_valid_entity(right, candidate), candidate, rules) is None
