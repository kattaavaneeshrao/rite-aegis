"""The lifecycle rules, as a pure function: state and input in, decision out.

No I/O, no clock, no database. `service` loads the state, calls `decide` and applies the decision.
Moving into an active status (or into `PR_OPEN` to publish) is never decided here directly: the
decision *queues* it, and `admit` later checks the slot limit and the stop controls.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from aegis_sdlc.core.domain import (
    STAGE_FOR_STATUS,
    TERMINAL_STATUSES,
    EventType,
    Stage,
    WorkItemStatus,
)
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.outcomes import (
    Answer,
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
    Signal,
    StageError,
    StageOutcome,
    TestsFailed,
    TestWritten,
    Verified,
)

type Input = StageOutcome | Signal

# The error retry rule: one retry, so the second failed attempt of a stage ends the item.
_MAX_ATTEMPTS = 2
# a failed Post QA gets one full retry in total, then a person takes over
_POST_QA_RETRIES = 1


@dataclass(frozen=True)
class Limits:
    max_rounds: int


@dataclass(frozen=True)
class OpenQuestion:
    id: str
    resume_status: WorkItemStatus


@dataclass(frozen=True)
class ItemState:
    """What `decide` needs to know about an item."""

    status: WorkItemStatus
    round: int
    # attempt number of the item's current stage run
    attempt: int = 1
    # True while `next_status` is set: the item already decided its next move
    queued: bool = False
    open_question: OpenQuestion | None = None
    summary: Mapping[str, JsonValue] = field(default_factory=dict)
    pr_url: str | None = None
    # the commit of the last publish (None before the first, or for a host that reports none)
    head_sha: str | None = None
    # the time of this decision (ISO 8601, UTC); the machine has no clock, the service passes it in
    now: str | None = None


@dataclass(frozen=True)
class EventDraft:
    type: EventType
    data: dict[str, JsonValue]


@dataclass(frozen=True)
class ItemUpdate:
    """Fields to write on the item; None leaves a field alone."""

    reproducible: bool | None = None
    not_reproducible_reason: str | None = None
    branch_name: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    head_sha: str | None = None
    reason: str | None = None
    reason_detail: str | None = None
    # merged into the item's summary
    summary: Mapping[str, JsonValue] | None = None
    findings: list[JsonValue] | None = None


@dataclass(frozen=True)
class NewQuestion:
    """Pause the item: ask the client. The service adds the `needs_info` event with the new id."""

    stage: Stage
    question: str
    resume_status: WorkItemStatus


@dataclass(frozen=True)
class RecordedAnswer:
    text: str
    answered_by: str


@dataclass(frozen=True)
class Decision:
    """What to do. `status` moves the item now, `queue` asks `admit` to move it later."""

    label: str
    rationale: str
    status: WorkItemStatus | None = None
    queue: WorkItemStatus | None = None
    round: int | None = None
    update: ItemUpdate = field(default_factory=ItemUpdate)
    events: tuple[EventDraft, ...] = ()
    question: NewQuestion | None = None
    answer: RecordedAnswer | None = None
    ignored: bool = False


type _Handler = Callable[[ItemState, Input, Limits], Decision | None]


def decide(state: ItemState, inp: Input, limits: Limits) -> Decision:
    """Apply the lifecycle rules to one input.

    Anything no rule covers is ignored (and says so in its label), including every input once the
    item is terminal.

    Args:
        state: The item as it is now.
        inp: A stage outcome or an outside signal.
        limits: Rework budget.

    Returns:
        The decision; `ignored` is set when nothing should change.
    """
    if state.status in TERMINAL_STATUSES:
        return _ignore(state, inp)
    if isinstance(inp, Cancel):
        return _cancel(inp)
    handler = _HANDLERS.get(state.status)
    decision = handler(state, inp, limits) if handler is not None else None
    return decision if decision is not None else _ignore(state, inp)


def _ignore(state: ItemState, inp: Input) -> Decision:
    return Decision(
        label=f"ignored: {inp.kind} while {state.status.value}", rationale="no rule applies", ignored=True
    )


def _queue(
    to: WorkItemStatus,
    rationale: str,
    *,
    round: int | None = None,
    update: ItemUpdate | None = None,
    answer: RecordedAnswer | None = None,
) -> Decision:
    return Decision(
        label=f"queue {to.value}",
        rationale=rationale,
        queue=to,
        round=round,
        update=update or ItemUpdate(),
        answer=answer,
    )


def _stage_name(status: WorkItemStatus) -> str:
    return STAGE_FOR_STATUS[status].value


def _failure(reason: str, detail: str, rationale: str) -> Decision:
    return Decision(
        label=f"failed: {reason}",
        rationale=rationale,
        status=WorkItemStatus.FAILED,
        update=ItemUpdate(reason=reason, reason_detail=detail),
        events=(EventDraft(EventType.FAILED, {"reason": reason, "detail": detail}),),
    )


def _cancel(signal: Cancel) -> Decision:
    return Decision(
        label="cancelled",
        rationale=f"cancelled by {signal.by}",
        status=WorkItemStatus.CANCELLED,
        update=ItemUpdate(reason="cancelled", reason_detail=signal.reason),
        events=(EventDraft(EventType.FAILED, {"reason": "cancelled", "detail": signal.reason}),),
    )


def _rework(state: ItemState, limits: Limits, cause: str, details: dict[str, JsonValue]) -> Decision:
    if state.round >= limits.max_rounds:
        return _failure(
            "rounds_exhausted",
            f"{cause} after {state.round} round(s)",
            f"the rework budget of {limits.max_rounds} rounds is spent",
        )
    number = state.round + 1
    return Decision(
        label=f"rework: {cause}",
        rationale=f"{cause}; starting round {number}",
        queue=WorkItemStatus.CODING,
        round=number,
        events=(EventDraft(EventType.REWORK, {"round": number, "cause": cause, "details": details}),),
    )


def _not_reproducible(reason: str, summary: Mapping[str, JsonValue] | None = None) -> Decision:
    return Decision(
        label="not reproducible: skip the test stage",
        rationale=reason,
        queue=WorkItemStatus.CODING,
        round=1,
        update=ItemUpdate(reproducible=False, not_reproducible_reason=reason, summary=summary),
        events=(EventDraft(EventType.NOT_REPRODUCIBLE, {"reason": reason}),),
    )


def _ask(state: ItemState, question: str) -> Decision:
    return Decision(
        label="needs_info",
        rationale=f"{_stage_name(state.status)} needs an answer",
        status=WorkItemStatus.NEEDS_INFO,
        question=NewQuestion(STAGE_FOR_STATUS[state.status], question, state.status),
    )


def _stage_failed(state: ItemState, outcome: Failed) -> Decision:
    return _failure(
        "stage_failed", f"{_stage_name(state.status)}: {outcome.reason}", "the stage reported failure"
    )


def _stage_error(state: ItemState, outcome: StageError) -> Decision:
    if state.attempt < _MAX_ATTEMPTS:
        return _queue(state.status, f"{_stage_name(state.status)} errored ({outcome.detail}); retrying")
    return _failure(
        "stage_error",
        f"{_stage_name(state.status)}: {outcome.detail}",
        f"the stage errored on attempt {state.attempt}",
    )


def _findings(findings: list[Finding]) -> list[JsonValue]:
    return [finding.model_dump(mode="json") for finding in findings]


def _plan_summary(plan: PlanReady) -> dict[str, JsonValue]:
    summary: dict[str, JsonValue] = {"plan": plan.plan}
    if plan.affected_files:
        summary["affected_files"] = list(plan.affected_files)
    if plan.acceptance_criteria:
        summary["acceptance_criteria"] = list(plan.acceptance_criteria)
    return summary


def _test_summary(test: TestWritten) -> dict[str, JsonValue]:
    summary: dict[str, JsonValue] = {"test_files": list(test.test_files)}
    if test.expected_symptom:
        summary["expected_symptom"] = test.expected_symptom
    if test.acceptance_checks:
        summary["acceptance_checks"] = list(test.acceptance_checks)
    if test.red_evidence:
        summary["red_evidence"] = test.red_evidence
    return summary


def _pre_qa(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case Reproduced(cause="code"):
            pre_qa: dict[str, JsonValue] = {
                "evidence": inp.evidence,
                "steps": list(inp.steps),
                "summary": inp.summary,
                "error_signature": inp.error_signature,
                "acceptance_criteria": [
                    {"text": c.text, "read_only_checkable": c.read_only_checkable}
                    for c in inp.acceptance_criteria
                ],
            }
            if inp.reproduced_on is not None:
                pre_qa["reproduced_on"] = inp.reproduced_on
            if inp.app_down is not None:
                pre_qa["app_down"] = inp.app_down.model_dump(mode="json")
            return _queue(
                WorkItemStatus.PLANNING,
                "the problem reproduces in the code",
                update=ItemUpdate(reproducible=True, summary={"pre_qa": pre_qa}),
            )
        case Reproduced(cause="environment"):
            data: dict[str, JsonValue] = {
                "summary": inp.summary,
                "suggested_fix": inp.suggested_fix,
                "evidence": inp.evidence,
            }
            if inp.reproduced_on is not None:
                data["reproduced_on"] = inp.reproduced_on
            if inp.app_down is not None:
                data["app_down"] = inp.app_down.model_dump(mode="json")
            return Decision(
                label="environment issue: waiting for a person",
                rationale="the problem reproduces, but the environment is at fault",
                status=WorkItemStatus.ENVIRONMENT_ISSUE,
                events=(EventDraft(EventType.ENVIRONMENT_ISSUE, data),),
            )
        case NotReproduced():
            return Decision(
                label="not reproducible: the item ends",
                rationale=inp.reason,
                status=WorkItemStatus.NOT_REPRODUCIBLE,
                update=ItemUpdate(reproducible=False, not_reproducible_reason=inp.reason),
                events=(EventDraft(EventType.NOT_REPRODUCIBLE, {"reason": inp.reason}),),
            )
        case NeedsInfo():
            return _ask(state, inp.question)
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return None


def _planning(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case PlanReady() as plan:
            return _queue(
                WorkItemStatus.CODING,
                "the plan is ready",
                round=max(state.round, 1),
                update=ItemUpdate(summary=_plan_summary(plan)),
            )
        case NeedsInfo():
            return _ask(state, inp.question)
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return None


def _writing_test(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case TestWritten():
            return _queue(
                WorkItemStatus.CODING,
                "a failing test reproduces the problem",
                round=1,
                update=ItemUpdate(reproducible=True, summary=_test_summary(inp)),
            )
        case NotReproduced():
            return _not_reproducible(inp.reason)
        case NeedsInfo():
            return _ask(state, inp.question)
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return None


def _coding(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case ChangeReady():
            return _queue(
                WorkItemStatus.TESTING,
                "the change is ready",
                update=ItemUpdate(summary={"change_summary": inp.summary, "files": list(inp.files)}),
            )
        case NeedsInfo():
            return _ask(state, inp.question)
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return None


def _testing(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case Passed():
            return _queue(WorkItemStatus.SCANNING, "the tests pass")
        case TestsFailed():
            details: dict[str, JsonValue] = {"new_failures": list(inp.new_failures), "summary": inp.summary}
            return _rework(state, limits, "test_failures", details)
        case CannotRun():
            return _ask(state, inp.question)
        case StageError():
            return _stage_error(state, inp)
    return None


def _scanning(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case Clean():
            return _queue(
                WorkItemStatus.REVIEWING,
                "the scanners found nothing new that blocks",
                update=ItemUpdate(summary={"scan_notes": _findings(inp.findings)}),
            )
        case Blockers():
            return _rework(state, limits, "scanner_blockers", {"findings": _findings(inp.findings)})
        case StageError():
            return _stage_error(state, inp)
    return None


def _reviewing(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case NoBlockers():
            return _queue(
                WorkItemStatus.PR_OPEN,
                "the review found no blockers",
                update=ItemUpdate(
                    findings=_findings(inp.findings),
                    summary={"result": inp.result} if inp.result is not None else None,
                ),
            )
        case Blockers():
            return _rework(state, limits, "review_blockers", {"findings": _findings(inp.findings)})
        case StageError():
            return _stage_error(state, inp)
    return None


def _publishing(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case Published():
            opened: dict[str, JsonValue] = {
                "pr_url": inp.pr_url,
                "pr_number": inp.pr_number,
                "branch": inp.branch,
            }
            return Decision(
                label="published",
                rationale="the branch is pushed and the pull request is up to date; waiting for CI",
                update=ItemUpdate(
                    branch_name=inp.branch,
                    pr_number=inp.pr_number,
                    pr_url=inp.pr_url,
                    head_sha=inp.head_sha,
                ),
                events=(EventDraft(EventType.PR_OPENED, opened),) if inp.first else (),
            )
        case CiResult() as ci if _stale_ci(state, ci):
            return Decision(
                label="ignored: CI result for another commit",
                rationale=f"the result is for {ci.head_sha}, the branch is at {state.head_sha}",
                ignored=True,
            )
        case CiResult(state="green"):
            return _ci_green(state)
        case CiResult() as ci:
            return None if state.queued else _rework(state, limits, "ci_red", {"detail": ci.detail})
        case CiTimeout():
            return _ci_timeout(state)
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return _after_pr(state, inp)


def _stale_ci(state: ItemState, ci: CiResult) -> bool:
    """A CI result that is not for the commit the branch is at now (an old run finishing after a new push)."""
    return state.head_sha is not None and ci.head_sha != state.head_sha


def _ci_timeout(state: ItemState) -> Decision | None:
    # only for a published pull request with no move pending; the tick checks no publish is running
    if state.queued or state.pr_url is None:
        return None
    return _failure("ci_timeout", "no CI result arrived for the pull request in time", "CI never reported")


def _ci_green(state: ItemState) -> Decision | None:
    if state.queued:
        return None
    return Decision(
        label="done",
        rationale="CI is green on the pull request",
        status=WorkItemStatus.DONE,
        events=(EventDraft(EventType.DONE, {"pr_url": state.pr_url, "summary": dict(state.summary)}),),
    )


def _after_pr(state: ItemState, inp: Input) -> Decision | None:
    """Signals about the pull request, valid while it is open (`PR_OPEN`) and once it is `DONE`."""
    match inp:
        case PrMerged():
            return Decision(
                label="merged: deployment check next",
                rationale=f"merged by {inp.by}",
                status=WorkItemStatus.MERGED,
                queue=WorkItemStatus.DEPLOYING,
                events=(
                    EventDraft(
                        EventType.MERGED,
                        {"pr_url": state.pr_url, "merged_by": inp.by, "summary": dict(state.summary)},
                    ),
                ),
            )
        case PrClosed():
            return Decision(
                label="closed",
                rationale=f"closed by {inp.by}",
                status=WorkItemStatus.CLOSED,
                events=(EventDraft(EventType.CLOSED, {"pr_url": state.pr_url, "closed_by": inp.by}),),
            )
    return None


def _done(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    if isinstance(inp, ChangesRequested) and not state.queued:
        return _rework(state, limits, "changes_requested", {"comments": list(inp.comments), "by": inp.by})
    return _after_pr(state, inp)


def _merged(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    # the merge already queued DEPLOYING; nothing else moves a merged item
    return None


def _deploying(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case Deployed():
            return Decision(
                label="deployed: post QA next",
                rationale="the deployed app runs the merged commit",
                queue=WorkItemStatus.POST_QA,
                update=ItemUpdate(summary={"deployed": {"head_sha": inp.head_sha, "deployed_at": state.now}}),
                events=(
                    EventDraft(EventType.DEPLOYED, {"head_sha": inp.head_sha, "evidence": inp.evidence}),
                ),
            )
        case NotDeployed():
            return _failure("deploy_not_confirmed", inp.reason, "the deployment could not be confirmed")
        case NotYet():
            # check again later: `admit` holds the re-run back for the poll interval
            return _queue(WorkItemStatus.DEPLOYING, f"not confirmed yet: {inp.waiting_for}")
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return None


def _resolved_data(state: ItemState, inp: Verified) -> dict[str, JsonValue]:
    """What Oversight needs to start the 7-day watch."""
    pre_qa = state.summary.get("pre_qa")
    deployed = state.summary.get("deployed")
    signature = pre_qa.get("error_signature") if isinstance(pre_qa, dict) else None
    sha = deployed.get("head_sha") if isinstance(deployed, dict) else None
    at = deployed.get("deployed_at") if isinstance(deployed, dict) else None
    return {
        "evidence": inp.evidence,
        "summary": dict(state.summary),
        "error_signature": signature if isinstance(signature, str) else "",
        "merge_sha": sha if isinstance(sha, str) else state.head_sha,
        "deployed_at": at if isinstance(at, str) else state.now,
        "pr_url": state.pr_url,
    }


def _post_qa(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case Verified():
            return Decision(
                label="resolved",
                rationale="the deployed app behaves as the plan expects",
                status=WorkItemStatus.RESOLVED,
                events=(EventDraft(EventType.RESOLVED, _resolved_data(state, inp)),),
            )
        case NotVerified():
            failures = state.summary.get("post_qa_failures")
            if isinstance(failures, int) and failures >= _POST_QA_RETRIES:
                return _failure(
                    "post_qa_retry_exhausted",
                    f"post QA did not verify after the retry: {inp.details}",
                    "a failed post QA gets one full retry, then a person takes over",
                )
            if state.round >= limits.max_rounds:
                return _failure(
                    "rounds_exhausted",
                    f"post QA did not verify after {state.round} round(s): {inp.details}",
                    f"the rework budget of {limits.max_rounds} rounds is spent",
                )
            number = state.round + 1
            return Decision(
                label="post QA failed: planning again",
                rationale=f"the deployed app does not behave as expected; starting round {number}",
                queue=WorkItemStatus.PLANNING,
                round=number,
                update=ItemUpdate(
                    summary={"post_qa_failures": (failures if isinstance(failures, int) else 0) + 1}
                ),
                events=(EventDraft(EventType.POST_QA_FAILED, {"round": number, "details": inp.details}),),
            )
        case NeedsInfo():
            return _ask(state, inp.question)
        case Failed():
            return _stage_failed(state, inp)
        case StageError():
            return _stage_error(state, inp)
    return None


def _environment_issue(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    match inp:
        case EnvironmentResolved():
            return Decision(
                label="closed: environment resolved",
                rationale=f"confirmed resolved by {inp.by}",
                status=WorkItemStatus.CLOSED,
                update=ItemUpdate(reason="environment_resolved", reason_detail=inp.note),
                events=(EventDraft(EventType.CLOSED, {"reason": "environment_resolved", "by": inp.by}),),
            )
    return None


def _needs_info(state: ItemState, inp: Input, limits: Limits) -> Decision | None:
    question = state.open_question
    if isinstance(inp, NoAnswer) and question is not None:
        return _failure("no_answer", "the question was not answered in time", "nobody answered")
    if isinstance(inp, Answer) and question is not None and inp.question_id == question.id:
        return _queue(
            question.resume_status,
            f"answered by {inp.answered_by}",
            answer=RecordedAnswer(inp.text, inp.answered_by),
        )
    return None


_HANDLERS: dict[WorkItemStatus, _Handler] = {
    WorkItemStatus.PRE_QA: _pre_qa,
    WorkItemStatus.PLANNING: _planning,
    WorkItemStatus.WRITING_TEST: _writing_test,
    WorkItemStatus.CODING: _coding,
    WorkItemStatus.TESTING: _testing,
    WorkItemStatus.SCANNING: _scanning,
    WorkItemStatus.REVIEWING: _reviewing,
    WorkItemStatus.PR_OPEN: _publishing,
    WorkItemStatus.DONE: _done,
    WorkItemStatus.NEEDS_INFO: _needs_info,
    WorkItemStatus.ENVIRONMENT_ISSUE: _environment_issue,
    WorkItemStatus.MERGED: _merged,
    WorkItemStatus.DEPLOYING: _deploying,
    WorkItemStatus.POST_QA: _post_qa,
}
