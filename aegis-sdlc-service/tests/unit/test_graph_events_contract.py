"""Every event the graph's own code can write matches the contract Aegis reads (`schemas.event_data`, which the contract
test pins to `contracts/sdlc-service.v1.yaml`). The v5 flow's own events are covered by its tests; these are the ones
written when the Supervisor, the Dev Lead or a hard limit decides something the v5 flow would not have."""

from __future__ import annotations

import pytest

from aegis_sdlc.core.domain import EventType, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.graph.project import _fail, to_item_decision
from aegis_sdlc.pipeline.machine import ItemState, Limits
from aegis_sdlc.pipeline.outcomes import (
    Blockers,
    CiResult,
    Finding,
    NotReproduced,
    PlanReady,
    PrClosed,
    Published,
    Reproduced,
    Signal,
    StageError,
    StageOutcome,
    TestsFailed,
    Verified,
)
from aegis_sdlc.schemas.event_data import EVENT_DATA

LIMITS = Limits(max_rounds=3)
CODE = Reproduced(cause="code", evidence="500 on /total", summary="the total fails")
ENV = Reproduced(cause="environment", evidence="DNS fails", summary="no DNS", suggested_fix="fix DNS")
PUBLISHED = Published(branch="sdlc/inc", pr_number=7, pr_url="https://x/pull/7", first=True, head_sha="abc")


def _record(**fields: JsonValue) -> dict[str, JsonValue]:
    return {"reason": "because the rules say so", "rule_applied": "R1", **fields}


def _state(status: WorkItemStatus, **fields: object) -> ItemState:
    return ItemState(status=status, round=1, **fields)  # type: ignore[arg-type]


CASES: list[tuple[str, ItemState, dict[str, JsonValue], StageOutcome | Signal | None]] = [
    # the hard limits
    *[
        (
            f"limit {limit}",
            _state(WorkItemStatus.CODING),
            _record(decider="limit", action="finish", end_reason="failed", limit=limit),
            None,
        )
        for limit in ("rounds", "budget", "decisions", "repeats")
    ],
    # endings the Supervisor chose where the v5 flow would have gone on
    ("failed", _state(WorkItemStatus.PLANNING), _record(action="finish", end_reason="failed"), None),
    (
        "failed after an agent error",
        _state(WorkItemStatus.CODING),
        _record(action="finish", end_reason="failed"),
        StageError(detail="RuntimeError"),
    ),
    (
        "not reproducible after a plan without a reproduction",
        _state(WorkItemStatus.PLANNING),
        _record(action="finish", end_reason="not_reproducible"),
        PlanReady(plan="nothing to fix", reproducible=False),
    ),
    (
        "environment issue",
        _state(WorkItemStatus.PLANNING),
        _record(action="finish", end_reason="environment_issue", guidance="restart the DNS"),
        ENV,
    ),
    # endings without their evidence: the writer fails the item instead
    (
        "resolved without evidence",
        _state(WorkItemStatus.CODING),
        _record(action="finish", end_reason="resolved"),
        CODE,
    ),
    (
        "closed without evidence",
        _state(WorkItemStatus.REVIEWING),
        _record(action="finish", end_reason="closed"),
        None,
    ),
    # endings with their evidence (the v5 flow's own decision)
    (
        "resolved",
        _state(
            WorkItemStatus.POST_QA, pr_url="https://x/pull/7", head_sha="abc", now="2026-11-25T10:00:00+00:00"
        ),
        _record(action="finish", end_reason="resolved"),
        Verified(evidence="the total keeps the last item"),
    ),
    (
        "closed",
        _state(WorkItemStatus.PR_OPEN, pr_url="https://x/pull/7"),
        _record(action="finish", end_reason="closed"),
        PrClosed(by="bob"),
    ),
    # runs the Supervisor or the Dev Lead chose (facts such as a published pull request still go out)
    (
        "run after a publish",
        _state(WorkItemStatus.PR_OPEN),
        _record(action="run", target="deploy_checker"),
        PUBLISHED,
    ),
    (
        "dev team after review blockers",
        _state(WorkItemStatus.REVIEWING),
        _record(action="run", target="dev_team"),
        Blockers(findings=[Finding(source="semgrep", severity="blocker", message="sql injection")]),
    ),
    (
        "dev lead runs dev qa",
        _state(WorkItemStatus.CODING),
        _record(decider="dev_lead", action="run_dev_qa"),
        None,
    ),
    (
        "a question",
        _state(WorkItemStatus.PLANNING),
        _record(action="ask_person", question="Which tenant?"),
        CODE,
    ),
    ("a wait", _state(WorkItemStatus.PR_OPEN), _record(action="wait", waiting_for=["ci"]), PUBLISHED),
    (
        "not reproducible with Pre QA's finding",
        _state(WorkItemStatus.PRE_QA),
        _record(action="finish", end_reason="not_reproducible"),
        NotReproduced(reason="passes on main"),
    ),
]


@pytest.mark.parametrize(("name", "state", "record", "inp"), CASES, ids=[c[0] for c in CASES])
def test_every_event_the_graph_writes_matches_the_contract(
    name: str, state: ItemState, record: dict[str, JsonValue], inp: StageOutcome | Signal | None
) -> None:
    decision = to_item_decision(state, record, inp, LIMITS, coder_round=2)
    for event in decision.events:
        EVENT_DATA[event.type].model_validate(event.data)


def test_resolved_and_closed_without_evidence_are_failures_not_facts() -> None:
    for end in ("resolved", "closed"):
        decision = to_item_decision(
            _state(WorkItemStatus.CODING), _record(action="finish", end_reason=end), CODE, LIMITS
        )
        assert decision.status is WorkItemStatus.FAILED
        assert [e.type for e in decision.events] == [EventType.FAILED]


@pytest.mark.parametrize("reason", ["stage_failed", "stage_error", "rounds_exhausted"])
def test_the_failures_recovery_writes_match_the_contract(reason: str) -> None:
    # the give-up time, a stalled item and a run that keeps timing out fail the item with these
    decision = _fail("", reason, "supervisor: no decision for 24 h (no model)", "why")
    for event in decision.events:
        EVENT_DATA[event.type].model_validate(event.data)


def test_the_dev_leads_coder_run_after_failed_tests_is_not_a_new_round() -> None:
    failed = TestsFailed(new_failures=["t::a"], summary="1 failed")
    lead = _record(decider="dev_lead", action="run_coder")
    decision = to_item_decision(_state(WorkItemStatus.TESTING), lead, failed, LIMITS, coder_round=1)

    # v5 would have said "rework, round 2"; inside the Dev Lead's loop it is the same round, with no `rework` event
    assert decision.queue is WorkItemStatus.CODING
    assert decision.round == 1
    assert EventType.REWORK not in [e.type for e in decision.events]


def test_the_facts_of_every_input_since_the_last_write_are_written() -> None:
    # the PR agent published, and CI turned green before the Supervisor decided (a wait)
    state = _state(WorkItemStatus.PR_OPEN)
    green = CiResult(state="green")
    decision = to_item_decision(
        state, _record(action="wait", waiting_for=["merge"]), green, LIMITS, earlier=[PUBLISHED]
    )

    assert [e.type for e in decision.events].count(EventType.PR_OPENED) == 1
    assert (decision.update.pr_number, decision.update.branch_name) == (7, "sdlc/inc")
    for event in decision.events:
        EVENT_DATA[event.type].model_validate(event.data)
