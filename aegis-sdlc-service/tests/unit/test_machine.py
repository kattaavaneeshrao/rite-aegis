"""The lifecycle rules as a table: one row per rule, plus properties over every (status, input) pair."""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from aegis_sdlc.core.domain import TERMINAL_STATUSES, EventType, Stage, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.machine import (
    Decision,
    Input,
    ItemState,
    Limits,
    OpenQuestion,
    decide,
)
from aegis_sdlc.pipeline.outcomes import (
    Answer,
    AppDownFacts,
    Blockers,
    Cancel,
    CannotRun,
    ChangeReady,
    ChangesRequested,
    CiResult,
    CiTimeout,
    Clean,
    Deployed,
    EnvironmentResolved,
    Failed,
    Finding,
    NeedsInfo,
    NoAnswer,
    NoBlockers,
    NotDeployed,
    NotReproduced,
    NotVerified,
    NotYet,
    Passed,
    PlanReady,
    PrClosed,
    PrMerged,
    Published,
    Reproduced,
    StageError,
    TestsFailed,
    TestWritten,
    Verified,
)

S = WorkItemStatus
LIMITS = Limits(max_rounds=3)
FINDING = Finding(source="ruff", severity="blocker", message="bad")
PUBLISHED = Published(branch="b", pr_number=7, pr_url="https://x/7", first=True)


@dataclass(frozen=True)
class Expect:
    queue: WorkItemStatus | None = None
    status: WorkItemStatus | None = None
    round: int | None = None
    events: tuple[EventType, ...] = ()
    reason: str | None = None


def _state(
    status: WorkItemStatus,
    *,
    round: int = 1,
    attempt: int = 1,
    queued: bool = False,
    open_question: OpenQuestion | None = None,
    summary: dict[str, JsonValue] | None = None,
    pr_url: str | None = None,
) -> ItemState:
    return ItemState(
        status=status,
        round=round,
        attempt=attempt,
        queued=queued,
        open_question=open_question,
        summary=summary or {},
        pr_url=pr_url,
    )


def _summarize(decision: Decision) -> Expect:
    return Expect(
        queue=decision.queue,
        status=decision.status,
        round=decision.round,
        events=tuple(draft.type for draft in decision.events),
        reason=decision.update.reason,
    )


@dataclass(frozen=True)
class Row:
    name: str
    state: ItemState
    inp: Input
    expect: Expect


ROWS = [
    Row(
        "plan ready",
        _state(S.PLANNING, round=0),
        PlanReady(plan="p", reproducible=True),
        Expect(queue=S.CODING, round=1),
    ),
    Row(
        "test written",
        _state(S.WRITING_TEST, round=0),
        TestWritten(test_files=["t.py"]),
        Expect(queue=S.CODING, round=1),
    ),
    Row(
        "not reproduced",
        _state(S.WRITING_TEST, round=0),
        NotReproduced(reason="nope"),
        Expect(queue=S.CODING, round=1, events=(EventType.NOT_REPRODUCIBLE,)),
    ),
    Row("change ready", _state(S.CODING), ChangeReady(summary="s", files=["a"]), Expect(queue=S.TESTING)),
    Row("tests pass", _state(S.TESTING), Passed(summary="ok"), Expect(queue=S.SCANNING)),
    Row(
        "tests fail",
        _state(S.TESTING),
        TestsFailed(new_failures=["t"], summary="s"),
        Expect(queue=S.CODING, round=2, events=(EventType.REWORK,)),
    ),
    Row("scan clean", _state(S.SCANNING), Clean(), Expect(queue=S.REVIEWING)),
    Row(
        "scan blockers",
        _state(S.SCANNING),
        Blockers(findings=[FINDING]),
        Expect(queue=S.CODING, round=2, events=(EventType.REWORK,)),
    ),
    Row("review clean", _state(S.REVIEWING), NoBlockers(findings=[]), Expect(queue=S.PR_OPEN)),
    Row(
        "review blockers",
        _state(S.REVIEWING),
        Blockers(findings=[FINDING]),
        Expect(queue=S.CODING, round=2, events=(EventType.REWORK,)),
    ),
    Row("first publish", _state(S.PR_OPEN), PUBLISHED, Expect(events=(EventType.PR_OPENED,))),
    Row("later publish", _state(S.PR_OPEN), PUBLISHED.model_copy(update={"first": False}), Expect()),
    Row(
        "ci green",
        _state(S.PR_OPEN),
        CiResult(state="green"),
        Expect(status=S.DONE, events=(EventType.DONE,)),
    ),
    Row(
        "ci red",
        _state(S.PR_OPEN),
        CiResult(state="red", detail="boom"),
        Expect(queue=S.CODING, round=2, events=(EventType.REWORK,)),
    ),
    Row(
        "changes requested",
        _state(S.DONE),
        ChangesRequested(by="alice", comments=["rename"]),
        Expect(queue=S.CODING, round=2, events=(EventType.REWORK,)),
    ),
    Row(
        "merged while open",
        _state(S.PR_OPEN),
        PrMerged(by="alice"),
        Expect(status=S.MERGED, queue=S.DEPLOYING, events=(EventType.MERGED,)),
    ),
    Row(
        "merged when done",
        _state(S.DONE),
        PrMerged(by="alice"),
        Expect(status=S.MERGED, queue=S.DEPLOYING, events=(EventType.MERGED,)),
    ),
    Row(
        "closed while open",
        _state(S.PR_OPEN),
        PrClosed(by="alice"),
        Expect(status=S.CLOSED, events=(EventType.CLOSED,)),
    ),
    Row(
        "closed when done",
        _state(S.DONE),
        PrClosed(by="alice"),
        Expect(status=S.CLOSED, events=(EventType.CLOSED,)),
    ),
    Row(
        "answer",
        _state(S.NEEDS_INFO, open_question=OpenQuestion("q1", S.CODING)),
        Answer(question_id="q1", text="yes", answered_by="alice"),
        Expect(queue=S.CODING),
    ),
]
ROWS += [
    Row(
        f"{status.value} failed",
        _state(status),
        Failed(reason="boom"),
        Expect(status=S.FAILED, events=(EventType.FAILED,), reason="stage_failed"),
    )
    for status in (S.PLANNING, S.WRITING_TEST, S.CODING, S.PR_OPEN)
]
ROWS += [
    Row(
        f"{status.value} first error",
        _state(status),
        StageError(detail="TimeoutError"),
        Expect(queue=status),
    )
    for status in (S.PLANNING, S.WRITING_TEST, S.CODING, S.TESTING, S.SCANNING, S.REVIEWING, S.PR_OPEN)
]
ROWS += [
    Row(
        f"{status.value} second error",
        _state(status, attempt=2),
        StageError(detail="TimeoutError"),
        Expect(status=S.FAILED, events=(EventType.FAILED,), reason="stage_error"),
    )
    for status in (S.PLANNING, S.WRITING_TEST, S.CODING, S.TESTING, S.SCANNING, S.REVIEWING, S.PR_OPEN)
]
ROWS += [
    Row(
        f"cancel in {status.value}",
        _state(status),
        Cancel(by="alice", reason="changed my mind"),
        Expect(status=S.CANCELLED, events=(EventType.FAILED,), reason="cancelled"),
    )
    for status in WorkItemStatus
    if status not in TERMINAL_STATUSES
]


@pytest.mark.parametrize("row", ROWS, ids=lambda row: row.name)
def test_rule(row: Row) -> None:
    decision = decide(row.state, row.inp, LIMITS)

    assert not decision.ignored
    assert _summarize(decision) == row.expect


@pytest.mark.parametrize(
    ("status", "inp", "stage", "resume"),
    [
        (S.PLANNING, NeedsInfo(question="which?"), Stage.PLANNER, S.PLANNING),
        (S.WRITING_TEST, NeedsInfo(question="which?"), Stage.QA, S.WRITING_TEST),
        (S.CODING, NeedsInfo(question="which?"), Stage.CODER, S.CODING),
        (S.TESTING, CannotRun(question="how?"), Stage.TESTER, S.TESTING),
        (S.PRE_QA, NeedsInfo(question="which?"), Stage.PRE_QA, S.PRE_QA),
        (S.POST_QA, NeedsInfo(question="which?"), Stage.POST_QA, S.POST_QA),
    ],
)
def test_a_question_pauses_the_item_and_remembers_where_to_resume(
    status: WorkItemStatus, inp: Input, stage: Stage, resume: WorkItemStatus
) -> None:
    decision = decide(_state(status), inp, LIMITS)

    assert decision.status == S.NEEDS_INFO
    assert decision.question is not None
    assert (decision.question.stage, decision.question.resume_status) == (stage, resume)


def test_not_reproducible_is_recorded() -> None:
    decision = decide(_state(S.PRE_QA), NotReproduced(reason="passes on main"), LIMITS)

    assert decision.status == S.NOT_REPRODUCIBLE
    assert decision.update.reproducible is False
    assert decision.update.not_reproducible_reason == "passes on main"


def test_stage_summaries_accumulate_for_the_done_event() -> None:
    summary: dict[str, JsonValue] = {
        "plan": "p",
        "test_files": ["t.py"],
        "change_summary": "s",
        "files": ["a"],
    }

    decision = decide(
        _state(S.PR_OPEN, summary=summary, pr_url="https://x/7"), CiResult(state="green"), LIMITS
    )

    (event,) = decision.events
    assert event.data == {"pr_url": "https://x/7", "summary": summary}


def test_a_wrong_answer_is_ignored() -> None:
    state = _state(S.NEEDS_INFO, open_question=OpenQuestion("q1", S.CODING))

    wrong = decide(state, Answer(question_id="other", text="x", answered_by="a"), LIMITS)
    nothing_open = decide(_state(S.NEEDS_INFO), Answer(question_id="q1", text="x", answered_by="a"), LIMITS)

    assert wrong.ignored
    assert nothing_open.ignored
    assert wrong.label == "ignored: answer while NEEDS_INFO"


@pytest.mark.parametrize(
    ("status", "inp"),
    [
        (S.PR_OPEN, CiResult(state="green")),
        (S.PR_OPEN, CiResult(state="red")),
        (S.DONE, ChangesRequested(by="a", comments=["c"])),
    ],
)
def test_a_decision_already_taken_is_not_taken_twice(status: WorkItemStatus, inp: Input) -> None:
    assert decide(_state(status, queued=True), inp, LIMITS).ignored


def test_merged_while_a_rework_waits_still_ends_the_item() -> None:
    decision = decide(_state(S.DONE, queued=True), PrMerged(by="a"), LIMITS)

    assert decision.status == S.MERGED


ALL_INPUTS: list[Input] = [
    PlanReady(plan="p", reproducible=True),
    NeedsInfo(question="q"),
    Failed(reason="r"),
    TestWritten(test_files=[]),
    NotReproduced(reason="r"),
    Reproduced(cause="code", evidence="e"),
    Reproduced(cause="environment", evidence="e"),
    Deployed(head_sha="abc1234", evidence="e"),
    NotDeployed(reason="r"),
    NotYet(waiting_for="w", since="2026-01-01T00:00:00+00:00"),
    Verified(evidence="e"),
    NotVerified(details="d"),
    EnvironmentResolved(by="a"),
    ChangeReady(summary="s", files=[]),
    Passed(summary="s"),
    TestsFailed(new_failures=[], summary="s"),
    CannotRun(question="q"),
    Clean(),
    Blockers(findings=[]),
    NoBlockers(findings=[]),
    PUBLISHED,
    StageError(detail="d"),
    Answer(question_id="q1", text="t", answered_by="a"),
    Cancel(by="a", reason="r"),
    ChangesRequested(by="a", comments=[]),
    CiResult(state="green"),
    PrMerged(by="a"),
    PrClosed(by="a"),
    NoAnswer(),
    CiTimeout(),
]

# every (status, kind) pair some rule covers, from the table in the story (answers need an open question)
HANDLED = {
    (S.PRE_QA, "reproduced"),
    (S.PRE_QA, "not_reproduced"),
    (S.PRE_QA, "needs_info"),
    (S.PRE_QA, "failed"),
    (S.PRE_QA, "error"),
    (S.PLANNING, "plan_ready"),
    (S.PLANNING, "needs_info"),
    (S.PLANNING, "failed"),
    (S.PLANNING, "error"),
    (S.WRITING_TEST, "test_written"),
    (S.WRITING_TEST, "not_reproduced"),
    (S.WRITING_TEST, "needs_info"),
    (S.WRITING_TEST, "failed"),
    (S.WRITING_TEST, "error"),
    (S.CODING, "change_ready"),
    (S.CODING, "needs_info"),
    (S.CODING, "failed"),
    (S.CODING, "error"),
    (S.TESTING, "passed"),
    (S.TESTING, "tests_failed"),
    (S.TESTING, "cannot_run"),
    (S.TESTING, "error"),
    (S.SCANNING, "clean"),
    (S.SCANNING, "blockers"),
    (S.SCANNING, "error"),
    (S.REVIEWING, "no_blockers"),
    (S.REVIEWING, "blockers"),
    (S.REVIEWING, "error"),
    (S.PR_OPEN, "published"),
    (S.PR_OPEN, "ci"),
    (S.PR_OPEN, "pr_merged"),
    (S.PR_OPEN, "pr_closed"),
    (S.PR_OPEN, "failed"),
    (S.PR_OPEN, "error"),
    (S.DONE, "changes_requested"),
    (S.DONE, "pr_merged"),
    (S.DONE, "pr_closed"),
    (S.DEPLOYING, "deployed"),
    (S.DEPLOYING, "not_deployed"),
    (S.DEPLOYING, "not_yet"),
    (S.DEPLOYING, "failed"),
    (S.DEPLOYING, "error"),
    (S.POST_QA, "verified"),
    (S.POST_QA, "not_verified"),
    (S.POST_QA, "needs_info"),
    (S.POST_QA, "failed"),
    (S.POST_QA, "error"),
    (S.ENVIRONMENT_ISSUE, "environment_resolved"),
} | {(status, "cancel") for status in WorkItemStatus if status not in TERMINAL_STATUSES}


@pytest.mark.parametrize("status", list(WorkItemStatus))
def test_every_pair_without_a_rule_is_ignored(status: WorkItemStatus) -> None:
    for inp in ALL_INPUTS:
        decision = decide(_state(status), inp, LIMITS)

        assert decision.ignored == ((status, inp.kind) not in HANDLED), (status, inp.kind)
        if decision.ignored:
            assert decision.label == f"ignored: {inp.kind} while {status.value}"


@pytest.mark.parametrize("status", TERMINAL_STATUSES)
def test_terminal_statuses_ignore_everything(status: WorkItemStatus) -> None:
    state = _state(status, open_question=OpenQuestion("q1", S.CODING))

    assert all(decide(state, inp, LIMITS).ignored for inp in ALL_INPUTS)


@pytest.mark.parametrize("max_rounds", [1, 2, 3])
def test_round_never_exceeds_the_budget(max_rounds: int) -> None:
    limits = Limits(max_rounds=max_rounds)
    failing = TestsFailed(new_failures=["t"], summary="s")

    for current in range(max_rounds + 1):
        decision = decide(_state(S.TESTING, round=current), failing, limits)
        if current < max_rounds:
            assert decision.round == current + 1
            assert decision.queue == S.CODING
        else:
            assert decision.round is None
            assert decision.status == S.FAILED
            assert decision.update.reason == "rounds_exhausted"
            (event,) = decision.events
            assert event.type == EventType.FAILED
            assert event.data["reason"] == "rounds_exhausted"


def test_rework_details_carry_the_cause_and_the_evidence() -> None:
    decision = decide(_state(S.SCANNING), Blockers(findings=[FINDING]), LIMITS)

    (event,) = decision.events
    assert event.data == {
        "round": 2,
        "cause": "scanner_blockers",
        "details": {"findings": [FINDING.model_dump(mode="json")]},
    }


def test_an_unanswered_question_fails_the_item() -> None:
    state = _state(S.NEEDS_INFO, open_question=OpenQuestion("q1", S.CODING))

    decision = decide(state, NoAnswer(), LIMITS)

    assert (decision.status, decision.update.reason) == (S.FAILED, "no_answer")
    assert [draft.type for draft in decision.events] == [EventType.FAILED]
    assert decide(_state(S.NEEDS_INFO), NoAnswer(), LIMITS).ignored


def test_pre_qa_code_reproduction_queues_planning() -> None:
    decision = decide(
        _state(S.PRE_QA),
        Reproduced(cause="code", evidence="500 on /total", steps=["post 0"], summary="s"),
        LIMITS,
    )

    assert decision.queue == S.PLANNING
    assert decision.update.reproducible is True
    assert decision.update.summary == {
        "pre_qa": {
            "evidence": "500 on /total",
            "steps": ["post 0"],
            "summary": "s",
            "error_signature": "",
            "acceptance_criteria": [],
        }
    }


def test_pre_qa_environment_reproduction_waits_for_a_person() -> None:
    decision = decide(
        _state(S.PRE_QA),
        Reproduced(cause="environment", evidence="db down", summary="s", suggested_fix="restart"),
        LIMITS,
    )

    assert decision.status == S.ENVIRONMENT_ISSUE
    (event,) = decision.events
    assert event.type == EventType.ENVIRONMENT_ISSUE
    assert event.data == {"summary": "s", "suggested_fix": "restart", "evidence": "db down"}


def test_the_app_down_mode_is_recorded_in_the_summary_and_the_environment_event() -> None:
    facts = AppDownFacts(
        probe="GET / answered 502",
        deployed_commit="abc1234",
        commit_source="the app's version URL",
        started_in_sandbox=False,
        sandbox_result="the app exited with code 1",
    )
    code = decide(
        _state(S.PRE_QA),
        Reproduced(
            cause="code", evidence="e", summary="s", reproduced_on="sandbox (app down)", app_down=facts
        ),
        LIMITS,
    )
    assert code.update.summary is not None
    pre_qa = code.update.summary["pre_qa"]
    assert isinstance(pre_qa, dict)
    assert pre_qa["reproduced_on"] == "sandbox (app down)"
    assert isinstance(pre_qa["app_down"], dict) and pre_qa["app_down"]["deployed_commit"] == "abc1234"

    environment = decide(
        _state(S.PRE_QA),
        Reproduced(
            cause="environment",
            evidence="e",
            summary="s",
            suggested_fix="restart",
            reproduced_on="sandbox (app down)",
            app_down=facts.model_copy(update={"started_in_sandbox": True}),
        ),
        LIMITS,
    )
    (event,) = environment.events
    assert event.data["reproduced_on"] == "sandbox (app down)"
    assert isinstance(event.data["app_down"], dict) and event.data["app_down"]["started_in_sandbox"] is True


def test_pre_qa_not_reproduced_ends_the_item_as_not_reproducible() -> None:
    decision = decide(_state(S.PRE_QA), NotReproduced(reason="passes on main"), LIMITS)

    assert decision.status == S.NOT_REPRODUCIBLE
    assert decision.update.not_reproducible_reason == "passes on main"
    (event,) = decision.events
    assert (event.type, event.data) == (EventType.NOT_REPRODUCIBLE, {"reason": "passes on main"})


@pytest.mark.parametrize(("round", "expected_round"), [(0, 1), (1, 1), (2, 2)])
def test_plan_ready_queues_coding_whatever_the_reproducible_flag_says(
    round: int, expected_round: int
) -> None:
    for reproducible in (True, False):
        decision = decide(
            _state(S.PLANNING, round=round), PlanReady(plan="p", reproducible=reproducible), LIMITS
        )

        assert decision.queue == S.CODING
        assert decision.round == expected_round
        assert decision.events == ()


def test_deployed_queues_post_qa_and_records_the_commit() -> None:
    decision = decide(_state(S.DEPLOYING), Deployed(head_sha="abc1234", evidence="CI green"), LIMITS)

    assert decision.queue == S.POST_QA
    (event,) = decision.events
    assert (event.type, event.data) == (EventType.DEPLOYED, {"head_sha": "abc1234", "evidence": "CI green"})


def test_deployment_not_confirmed_fails_the_item() -> None:
    decision = decide(_state(S.DEPLOYING), NotDeployed(reason="CI never went green"), LIMITS)

    assert (decision.status, decision.update.reason) == (S.FAILED, "deploy_not_confirmed")


def test_deployment_not_confirmed_yet_queues_the_check_again_without_an_event() -> None:
    decision = decide(
        _state(S.DEPLOYING), NotYet(waiting_for="CI running", since="2026-01-01T00:00:00+00:00"), LIMITS
    )

    assert (decision.queue, decision.status, decision.events) == (S.DEPLOYING, None, ())


def test_post_qa_verified_resolves_the_item() -> None:
    decision = decide(_state(S.POST_QA, summary={"plan": "p"}), Verified(evidence="page loads"), LIMITS)

    assert decision.status == S.RESOLVED
    (event,) = decision.events
    assert (event.type, event.data) == (
        EventType.RESOLVED,
        {
            "evidence": "page loads",
            "summary": {"plan": "p"},
            "error_signature": "",
            "merge_sha": None,
            "deployed_at": None,
            "pr_url": None,
        },
    )


def test_post_qa_verified_carries_what_the_watch_needs() -> None:
    state = ItemState(
        status=S.POST_QA,
        round=1,
        summary={
            "pre_qa": {"error_signature": "WrongTotal:shop.total"},
            "deployed": {"head_sha": "abc1234", "deployed_at": "2026-01-01T00:00:00+00:00"},
        },
        pr_url="https://x/7",
        now="2026-01-02T00:00:00+00:00",
    )

    (event,) = decide(state, Verified(evidence="ok"), LIMITS).events

    assert {k: event.data[k] for k in ("error_signature", "merge_sha", "deployed_at", "pr_url")} == {
        "error_signature": "WrongTotal:shop.total",
        "merge_sha": "abc1234",
        "deployed_at": "2026-01-01T00:00:00+00:00",
        "pr_url": "https://x/7",
    }


def test_deployed_records_the_commit_and_time_in_the_summary() -> None:
    state = ItemState(status=S.DEPLOYING, round=1, now="2026-01-01T00:00:00+00:00")

    decision = decide(state, Deployed(head_sha="abc1234", evidence="e"), LIMITS)

    assert decision.update.summary == {
        "deployed": {"head_sha": "abc1234", "deployed_at": "2026-01-01T00:00:00+00:00"}
    }


def test_a_second_failed_post_qa_ends_the_item() -> None:
    first = decide(_state(S.POST_QA, round=1), NotVerified(details="still 500"), LIMITS)
    assert first.queue == S.PLANNING
    assert first.update.summary == {"post_qa_failures": 1}

    second = decide(
        _state(S.POST_QA, round=2, summary={"post_qa_failures": 1}), NotVerified(details="again"), LIMITS
    )

    assert (second.status, second.update.reason) == (S.FAILED, "post_qa_retry_exhausted")


def test_post_qa_not_verified_plans_another_round_under_the_budget() -> None:
    decision = decide(_state(S.POST_QA, round=1), NotVerified(details="still 500"), LIMITS)

    assert decision.queue == S.PLANNING
    assert decision.round == 2
    (event,) = decision.events
    assert (event.type, event.data) == (EventType.POST_QA_FAILED, {"round": 2, "details": "still 500"})


def test_post_qa_not_verified_at_the_budget_fails_the_item() -> None:
    decision = decide(_state(S.POST_QA, round=LIMITS.max_rounds), NotVerified(details="still 500"), LIMITS)

    assert (decision.status, decision.update.reason) == (S.FAILED, "rounds_exhausted")


def test_environment_resolved_closes_the_item() -> None:
    decision = decide(
        _state(S.ENVIRONMENT_ISSUE), EnvironmentResolved(by="alice", note="restarted the db"), LIMITS
    )

    assert decision.status == S.CLOSED
    assert (decision.update.reason, decision.update.reason_detail) == (
        "environment_resolved",
        "restarted the db",
    )
    (event,) = decision.events
    assert (event.type, event.data) == (
        EventType.CLOSED,
        {"reason": "environment_resolved", "by": "alice"},
    )


def test_cancel_works_while_waiting_for_the_environment() -> None:
    decision = decide(_state(S.ENVIRONMENT_ISSUE), Cancel(by="alice", reason="stop"), LIMITS)

    assert decision.status == S.CANCELLED


def test_merged_is_not_terminal_and_queues_the_deployment_check() -> None:
    assert S.MERGED not in TERMINAL_STATUSES
    decision = decide(_state(S.PR_OPEN), PrMerged(by="alice"), LIMITS)

    assert (decision.status, decision.queue) == (S.MERGED, S.DEPLOYING)


def test_missing_ci_fails_a_published_item_that_has_no_move_pending() -> None:
    published = _state(S.PR_OPEN, pr_url="https://x/7")

    decision = decide(published, CiTimeout(), LIMITS)

    assert (decision.status, decision.update.reason) == (S.FAILED, "ci_timeout")
    assert decide(_state(S.PR_OPEN), CiTimeout(), LIMITS).ignored
    assert decide(_state(S.PR_OPEN, pr_url="https://x/7", queued=True), CiTimeout(), LIMITS).ignored
