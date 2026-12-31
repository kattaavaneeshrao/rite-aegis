"""How a Supervisor decision is written on the work item: v5's own decision when the Supervisor chose v5's step,
otherwise one built from the Supervisor's reason."""

from __future__ import annotations

import pytest

from aegis_sdlc.core.domain import EventType, Stage, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.graph.project import to_item_decision
from aegis_sdlc.pipeline.machine import ItemState, Limits
from aegis_sdlc.pipeline.outcomes import NotReproduced, Reproduced

STATE = ItemState(status=WorkItemStatus.PRE_QA, round=0)
LIMITS = Limits(max_rounds=3)
CODE = Reproduced(cause="code", evidence="500 on /total", summary="the total fails")
ENV = Reproduced(cause="environment", evidence="DNS fails", summary="no DNS", suggested_fix="fix DNS")


def _record(**fields: JsonValue) -> dict[str, JsonValue]:
    return {"reason": "because the rules say so", "rule_applied": "R2", **fields}


def test_planner_after_a_code_reproduction_writes_what_v5_wrote() -> None:
    decision = to_item_decision(STATE, _record(action="run", target="planner"), CODE, LIMITS)
    assert decision.queue is WorkItemStatus.PLANNING
    assert decision.update.reproducible is True
    assert decision.update.summary is not None and "pre_qa" in decision.update.summary
    assert decision.label.startswith("supervisor: ")
    assert decision.rationale == "because the rules say so"


def test_planner_without_a_reproduction_is_queued_on_the_supervisors_reason() -> None:
    decision = to_item_decision(STATE, _record(action="run", target="planner"), None, LIMITS)
    assert decision.queue is WorkItemStatus.PLANNING
    assert decision.update.reproducible is None
    assert decision.label == "supervisor: run planner"


def test_not_reproducible_reuses_the_agents_reason() -> None:
    outcome = NotReproduced(reason="the page loads fine")
    decision = to_item_decision(
        STATE, _record(action="finish", end_reason="not_reproducible"), outcome, LIMITS
    )
    assert decision.status is WorkItemStatus.NOT_REPRODUCIBLE
    assert decision.events[0].data == {"reason": "the page loads fine"}


def test_the_supervisor_can_end_an_item_v5_would_have_planned() -> None:
    decision = to_item_decision(STATE, _record(action="finish", end_reason="not_reproducible"), CODE, LIMITS)
    assert decision.status is WorkItemStatus.NOT_REPRODUCIBLE
    assert decision.update.not_reproducible_reason == "because the rules say so"
    assert decision.events[0].data == {"reason": "because the rules say so"}


def test_environment_issue_keeps_pre_qas_findings() -> None:
    decision = to_item_decision(STATE, _record(action="finish", end_reason="environment_issue"), ENV, LIMITS)
    assert decision.status is WorkItemStatus.ENVIRONMENT_ISSUE
    event = decision.events[0]
    assert event.type is EventType.ENVIRONMENT_ISSUE
    assert (event.data["summary"], event.data["suggested_fix"]) == ("no DNS", "fix DNS")


def test_failed_is_a_stage_failure_with_the_supervisors_reason() -> None:
    decision = to_item_decision(STATE, _record(action="finish", end_reason="failed"), None, LIMITS)
    assert decision.status is WorkItemStatus.FAILED
    assert decision.events[0].data == {
        "reason": "stage_failed",
        "detail": "supervisor: because the rules say so",
    }


def test_asking_a_person_pauses_the_item_and_resumes_it_in_pre_qa() -> None:
    decision = to_item_decision(STATE, _record(action="ask_person", question="Which tenant?"), CODE, LIMITS)
    assert decision.status is WorkItemStatus.NEEDS_INFO
    assert decision.question is not None
    assert (decision.question.stage, decision.question.question) == (Stage.PRE_QA, "Which tenant?")
    assert decision.question.resume_status is WorkItemStatus.PRE_QA


def test_running_another_agent_queues_its_run() -> None:
    decision = to_item_decision(STATE, _record(action="run", target="security_scan"), None, LIMITS)
    assert decision.queue is WorkItemStatus.SCANNING
    assert decision.label == "supervisor: run security_scan"


def test_the_dev_team_starts_a_coder_round() -> None:
    decision = to_item_decision(STATE, _record(action="run", target="dev_team"), None, LIMITS, coder_round=2)
    assert (decision.queue, decision.round) == (WorkItemStatus.CODING, 2)


def test_the_dev_lead_queues_its_members() -> None:
    lead = _record(decider="dev_lead", action="run_dev_qa", rule_applied="T2")
    decision = to_item_decision(STATE, lead, None, LIMITS)
    assert decision.queue is WorkItemStatus.TESTING
    assert decision.label == "dev lead: run dev_qa"


@pytest.mark.parametrize(
    ("limit", "reason_code"), [("rounds", "rounds_exhausted"), ("budget", "stage_failed")]
)
def test_a_hard_limit_fails_the_item(limit: str, reason_code: str) -> None:
    record = _record(decider="limit", action="finish", end_reason="failed", limit=limit)
    decision = to_item_decision(STATE, record, None, LIMITS)
    assert decision.status is WorkItemStatus.FAILED
    assert decision.events[0].data["reason"] == reason_code


def test_a_decision_with_nothing_to_write_is_refused() -> None:
    with pytest.raises(ValueError, match="nothing to write"):
        to_item_decision(STATE, _record(action="dance"), None, LIMITS)
