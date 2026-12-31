"""The data of the events the machine emits validates against `schemas.event_data` (what the contract documents).

Each case runs `decide` on one input and validates the events it returns, so the schemas and the rules cannot drift apart.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from aegis_sdlc.core.domain import EventType, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.machine import Input, ItemState, Limits, OpenQuestion, decide
from aegis_sdlc.pipeline.outcomes import (
    Cancel,
    CiTimeout,
    Deployed,
    EnvironmentResolved,
    Failed,
    NoAnswer,
    NotDeployed,
    NotVerified,
    PrClosed,
    Reproduced,
    StageError,
    TestsFailed,
    Verified,
)
from aegis_sdlc.schemas.event_data import EVENT_DATA, ClosedData, FailedData

S = WorkItemStatus
LIMITS = Limits(max_rounds=3)
NOW = "2026-01-02T00:00:00+00:00"
PR = "https://github.com/acme/shop/pull/7"


def _state(
    status: WorkItemStatus,
    *,
    round: int = 1,
    attempt: int = 1,
    open_question: OpenQuestion | None = None,
    summary: dict[str, JsonValue] | None = None,
    pr_url: str | None = None,
) -> ItemState:
    return ItemState(
        status=status,
        round=round,
        attempt=attempt,
        open_question=open_question,
        summary=summary or {},
        pr_url=pr_url,
        now=NOW,
    )


def _emitted(state: ItemState, signal: Input) -> list[tuple[EventType, dict[str, JsonValue]]]:
    """The events the machine emits for one input, each validated against its documented data schema."""
    emitted = [(draft.type, draft.data) for draft in decide(state, signal, LIMITS).events]
    for event_type, data in emitted:
        EVENT_DATA[event_type].model_validate(data)
    return emitted


@pytest.mark.parametrize("suggested_fix", [None, "restart the staging database"])
def test_environment_issue_data_validates(suggested_fix: str | None) -> None:
    signal = Reproduced(
        cause="environment",
        evidence="503 from staging",
        summary="staging is down",
        suggested_fix=suggested_fix,
    )

    [(event_type, data)] = _emitted(_state(S.PRE_QA), signal)

    assert event_type == EventType.ENVIRONMENT_ISSUE
    assert data == {
        "summary": "staging is down",
        "suggested_fix": suggested_fix,
        "evidence": "503 from staging",
    }


def test_deployed_data_validates() -> None:
    [(event_type, data)] = _emitted(_state(S.DEPLOYING), Deployed(head_sha="abc1234", evidence="CI green"))

    assert (event_type, data) == (EventType.DEPLOYED, {"head_sha": "abc1234", "evidence": "CI green"})


def test_post_qa_failed_data_validates() -> None:
    [(event_type, data)] = _emitted(_state(S.POST_QA, round=1), NotVerified(details="still 500"))

    assert (event_type, data) == (EventType.POST_QA_FAILED, {"round": 2, "details": "still 500"})


def test_resolved_data_validates_without_the_watch_fields() -> None:
    [(event_type, data)] = _emitted(_state(S.POST_QA, summary={"plan": "p"}), Verified(evidence="page loads"))

    assert event_type == EventType.RESOLVED
    assert (data["error_signature"], data["merge_sha"], data["pr_url"]) == ("", None, None)


def test_resolved_data_validates_with_the_watch_fields() -> None:
    state = _state(
        S.POST_QA,
        summary={
            "pre_qa": {"error_signature": "WrongTotal:shop.total"},
            "deployed": {"head_sha": "abc1234", "deployed_at": NOW},
        },
        pr_url=PR,
    )

    [(event_type, data)] = _emitted(state, Verified(evidence="ok"))

    assert event_type == EventType.RESOLVED
    assert {k: data[k] for k in ("error_signature", "merge_sha", "deployed_at", "pr_url")} == {
        "error_signature": "WrongTotal:shop.total",
        "merge_sha": "abc1234",
        "deployed_at": NOW,
        "pr_url": PR,
    }


def test_environment_closure_validates_as_closed() -> None:
    [(event_type, data)] = _emitted(
        _state(S.ENVIRONMENT_ISSUE), EnvironmentResolved(by="alice", note="restarted")
    )

    assert (event_type, data) == (EventType.CLOSED, {"reason": "environment_resolved", "by": "alice"})


def test_pull_request_closure_validates_as_closed() -> None:
    [(event_type, data)] = _emitted(_state(S.PR_OPEN, pr_url=PR), PrClosed(by="alice"))

    assert (event_type, data) == (EventType.CLOSED, {"pr_url": PR, "closed_by": "alice"})


@pytest.mark.parametrize(
    "data",
    [
        {"pr_url": PR, "closed_by": "alice"},
        {"pr_url": None, "closed_by": "alice"},
        {"reason": "environment_resolved", "by": "alice"},
    ],
)
def test_closed_data_accepts_each_of_its_two_shapes(data: dict[str, JsonValue]) -> None:
    ClosedData.model_validate(data)


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"reason": "environment_resolved"},
        {"by": "alice"},
        {"reason": "environment_resolved", "by": "alice", "pr_url": PR},
        {"pr_url": PR, "closed_by": "alice", "by": "alice"},
        {"reason": "some_other_reason", "by": "alice"},
    ],
)
def test_closed_data_refuses_a_mix_of_the_two_shapes(data: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        ClosedData.model_validate(data)


# every input that makes the machine fail an item, with the reason it gives
FAILURES: list[tuple[ItemState, Input]] = [
    (_state(S.TESTING, round=3), TestsFailed(new_failures=["test_total"], summary="total is wrong")),
    (_state(S.CODING), Failed(reason="coder_no_change")),
    (_state(S.CODING, attempt=2), StageError(detail="timeout")),
    (_state(S.PLANNING), Cancel(by="alice", reason="no longer needed")),
    (_state(S.NEEDS_INFO, open_question=OpenQuestion(id="q1", resume_status=S.CODING)), NoAnswer()),
    (_state(S.PR_OPEN, pr_url=PR), CiTimeout()),
    (_state(S.DEPLOYING), NotDeployed(reason="no_app_profile")),
    (_state(S.POST_QA, round=2, summary={"post_qa_failures": 1}), NotVerified(details="again")),
]


def test_every_failure_the_machine_can_produce_is_a_documented_reason() -> None:
    reasons: set[str] = set()
    for state, signal in FAILURES:
        [(event_type, data)] = _emitted(state, signal)
        assert event_type == EventType.FAILED
        reasons.add(str(data["reason"]))

    assert reasons == set(FailedData.model_json_schema()["properties"]["reason"]["enum"])


def test_a_deployment_that_is_not_confirmed_keeps_the_checker_reason_as_the_detail() -> None:
    [(event_type, data)] = _emitted(_state(S.DEPLOYING), NotDeployed(reason="ci_failed: 2 checks red"))

    assert (event_type, data) == (
        EventType.FAILED,
        {"reason": "deploy_not_confirmed", "detail": "ci_failed: 2 checks red"},
    )
