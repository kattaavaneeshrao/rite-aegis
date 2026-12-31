"""Verify through the real workflows, in Core's time-skipping test server (Aegis v2 B6).

IncidentWorkflow, ActionWorkflow and ApprovalWorkflow run together with stand-in activities (the
ones of tests/test_action_workflows.py, with Verify's made to answer as each test says), so these
cover how the incident coordinates the quiet window, a pass, one retry through Diagnose and
Planning, a second failure, and an early end by a close. The activities themselves are covered
against PostgreSQL in tests/test_verify_activities.py.

The last two tests replay histories: one written by the code before B6 (it must still replay, the
`verify-v2` patch), and one written now.

Runs only when AEGIS_WORKFLOW_TESTS=1 (set in CI).
"""

import json
import os
from collections.abc import AsyncGenerator, Callable
from datetime import timedelta
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.client import WorkflowHistory
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer

from app.solution.types import SolutionOutcome, SolutionRequest
from app.verify.types import (
    CancelVerifyRequest,
    DraftFixRequest,
    StartVerifyRequest,
    VerifyRequest,
    VerifyResult,
    VerifyStarted,
)
from app.workflows import lifecycle
from app.workflows.incident import IncidentWorkflow
from app.workflows.types import (
    CloseRequest,
    ProposeRequest,
    ProposeResult,
    ResolveRequest,
)
from tests.incident_helpers import detection
from tests.test_action_workflows import (
    NEEDS_APPROVAL,
    Fakes,
    decide,
    run,
    start,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
    reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's test server",
)

WINDOW = 60
APPROVER = "approver@aegis.test"
HISTORIES = Path(__file__).resolve().parent / "fixtures" / "workflow_histories"

PASSED = VerifyResult(state="verified", attempt=1, next="resolved")
STILL_BROKEN = VerifyResult(
    state="failed",
    attempt=1,
    next="retry_diagnose",
    failed_attempt={
        "attempt": 1,
        "action_code": "A08",
        "window_seconds": WINDOW,
        "failed_checks": [{"name": "Rule F01 stayed quiet on STG", "detail": "fired again once"}],
    },
)
PASSED_ON_RETRY = VerifyResult(state="verified", attempt=2, next="resolved")
GAVE_UP = VerifyResult(state="failed", attempt=2, next="waiting_for_people")


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    environment = await WorkflowEnvironment.start_time_skipping()
    try:
        yield environment
    finally:
        await environment.shutdown()


class VerifyFakes(Fakes):
    """The action fakes, with Verify answering from `results` (one per run of the checks)."""

    def __init__(self, results: list[VerifyResult], *, proposals: list[ProposeResult]) -> None:
        super().__init__(proposals=proposals, polls=["succeeded"] * 6)
        self.results = list(results)
        self.window_seconds = WINDOW
        self.runs: list[VerifyRequest] = []
        self.cancelled: list[str] = []
        self.solutions: list[SolutionRequest] = []
        self.log: list[str] = []
        self.draft_fails = False

    @activity.defn(name="start_verification")
    async def start_verification(self, request: StartVerifyRequest) -> VerifyStarted:
        self.verifications.append(request)
        n = len(self.verifications)
        self.log.append(f"verify-start:{n}")
        return VerifyStarted(
            started=True,
            verification_id=f"v-{n}",
            attempt=n,
            window_seconds=self.window_seconds,
        )

    @activity.defn(name="run_verification")
    async def run_verification(self, request: VerifyRequest) -> VerifyResult:
        self.runs.append(request)
        self.log.append(f"verify-run:{request.verification_id}")
        return self.results.pop(0)

    @activity.defn(name="cancel_verification")
    async def cancel_verification(self, request: CancelVerifyRequest) -> bool:
        self.cancelled.append(request.verification_id)
        return True

    @activity.defn(name="draft_fix_record")
    async def draft_fix_record(self, request: DraftFixRequest) -> bool:
        if self.draft_fails:
            raise ApplicationError("the model and the fallback both failed", non_retryable=True)
        self.fix_records.append(request)
        self.log.append(f"fix-record:{request.verification_id}")
        return True

    @activity.defn(name="draft_solution")
    async def draft_solution(self, request: SolutionRequest) -> SolutionOutcome:
        self.solutions.append(request)
        self.log.append(f"diagnose:{request.trigger}")
        return SolutionOutcome(recorded=True, reason="drafted", version=1, source="agent")

    @activity.defn(name="propose_action")
    async def propose_action(self, request: ProposeRequest) -> ProposeResult:
        self.log.append(f"plan:{request.decision_seq}")
        return await Fakes.propose_action(self, request)

    @activity.defn(name="resolve_incident")
    async def resolve_incident(self, request: ResolveRequest) -> None:
        self.log.append("resolve")
        await Fakes.resolve_incident(self, request)


async def wait_for(
    env: WorkflowEnvironment, condition: Callable[[], object], seconds: int = 50
) -> None:
    for _ in range(seconds):
        if condition():
            return
        await env.sleep(timedelta(seconds=1))
    raise AssertionError("did not happen in time")


async def approve_next(env: WorkflowEnvironment, fakes: Fakes, n: int) -> None:
    """Approve plan n once it is open (a retry only gets there after the window)."""
    await wait_for(env, lambda: len(fakes.approval_ids) >= n, seconds=600)
    await decide(
        env,
        lifecycle.approval_workflow_id(fakes.approval_ids[n - 1]),
        approve=True,
        actor=f"{APPROVER}-{n}",
    )


# --- a pass ---


async def test_a_pass_resolves_the_incident_after_the_window_and_drafts_the_fix_record(
    env: WorkflowEnvironment,
) -> None:
    fakes = VerifyFakes([PASSED], proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        assert await handle.result() == "resolved"

    [verifying] = fakes.verifications
    assert verifying.action_run_id == "run-1"
    [resolved] = fakes.resolved
    assert resolved.action_run_id == "run-1"
    # In order: the checks, then the resolution, then the record (which is drafted for a
    # resolved incident, so it can never hold the resolution back).
    assert fakes.log == [
        "diagnose:opened",
        "plan:1",
        "verify-start:1",
        "verify-run:v-1",
        "resolve",
        "fix-record:v-1",
    ]
    assert fakes.closed == [] and fakes.cancelled == []


async def test_the_checks_wait_for_the_whole_window(env: WorkflowEnvironment) -> None:
    fakes = VerifyFakes([PASSED], proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        await wait_for(env, lambda: fakes.verifications)
        await env.sleep(timedelta(seconds=WINDOW - 20))
        assert fakes.runs == [], "the checks ran before the quiet window ended"
        assert await handle.result() == "resolved"
    assert len(fakes.runs) == 1


async def test_the_rule_firing_again_in_the_window_ends_it_early(env: WorkflowEnvironment) -> None:
    fakes = VerifyFakes([STILL_BROKEN], proposals=[NEEDS_APPROVAL] * 2)
    fakes.window_seconds = 3600
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        await wait_for(env, lambda: fakes.verifications)
        await handle.signal("detection", detection(event_id="evt-again"))
        # An hour of the window is left, but a repeat is a failure already: the checks run now,
        # and the failed attempt goes back to Diagnose and Planning.
        await wait_for(env, lambda: fakes.runs, seconds=5)
        await wait_for(env, lambda: len(fakes.approval_ids) == 2)
        assert fakes.log[-3:] == ["verify-run:v-1", "diagnose:verify_retry", "plan:2"]
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Enough"),
        )
        assert await handle.result() == "closed"


# --- a failure ---


async def test_a_first_failure_goes_back_to_diagnose_with_the_attempt_then_plans_again(
    env: WorkflowEnvironment,
) -> None:
    fakes = VerifyFakes([STILL_BROKEN, PASSED_ON_RETRY], proposals=[NEEDS_APPROVAL] * 2)
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        await approve_next(env, fakes, 2)
        assert await handle.result() == "resolved"

    # Diagnose ran again, told what failed; Planning and the gate came after it, and a person
    # approved the new plan.
    assert fakes.log == [
        "diagnose:opened",
        "plan:1",
        "verify-start:1",
        "verify-run:v-1",
        "diagnose:verify_retry",
        "plan:2",
        "verify-start:2",
        "verify-run:v-2",
        "resolve",
        "fix-record:v-2",
    ]
    again = fakes.solutions[1]
    assert again.trigger == "verify_retry"
    assert again.failed_attempt["failed_checks"][0]["detail"] == "fired again once"
    assert fakes.solutions[0].failed_attempt == {}
    assert [p.attempt for p in fakes.prepared] == [1, 2]
    assert all(p.needs_approval for p in fakes.prepared)
    [resolved] = fakes.resolved
    assert resolved.action_run_id == "run-2"
    assert [r.verification_id for r in fakes.fix_records] == ["v-2"]


async def test_a_second_failure_waits_for_people_and_does_not_try_a_third_time(
    env: WorkflowEnvironment,
) -> None:
    fakes = VerifyFakes([STILL_BROKEN, GAVE_UP], proposals=[NEEDS_APPROVAL] * 3)
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        await approve_next(env, fakes, 2)
        await wait_for(env, lambda: len(fakes.runs) == 2, seconds=600)
        # Days pass: nothing is proposed, nothing closes, nothing resolves.
        await env.sleep(timedelta(days=3))
        assert fakes.proposed == [1, 2]
        assert fakes.resolved == [] and fakes.fix_records == [] and fakes.closed == []
        described = await handle.describe()
        assert described.status is not None and described.status.name == "RUNNING"

        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Took it over"),
        )
        assert await handle.result() == "closed"

    assert fakes.cancelled == []
    [closed] = fakes.closed
    assert closed.close_reason == "closed_by_user"


# --- the window is interrupted ---


async def test_closing_the_incident_in_the_window_cancels_the_verification(
    env: WorkflowEnvironment,
) -> None:
    fakes = VerifyFakes([PASSED], proposals=[NEEDS_APPROVAL])
    fakes.window_seconds = 3600
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        await wait_for(env, lambda: fakes.verifications)
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Done by hand"),
        )
        assert await handle.result() == "closed"

    assert fakes.cancelled == ["v-1"]
    assert fakes.runs == [] and fakes.resolved == [] and fakes.fix_records == []


async def test_a_paused_verify_agent_holds_the_verdict_until_it_is_resumed(
    env: WorkflowEnvironment,
) -> None:
    paused = VerifyResult(state="paused", attempt=1)
    fakes = VerifyFakes([paused, paused, PASSED], proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        assert await handle.result() == "resolved"

    # The checks were asked for again each time it was still paused; nothing resolved before.
    assert len(fakes.runs) == 3
    assert fakes.log.index("resolve") > fakes.log.index("verify-run:v-1")
    assert len(fakes.resolved) == 1


async def test_a_fix_record_that_cannot_be_drafted_does_not_undo_the_resolution(
    env: WorkflowEnvironment,
) -> None:
    fakes = VerifyFakes([PASSED], proposals=[NEEDS_APPROVAL])
    fakes.draft_fails = True
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        assert await handle.result() == "resolved"

    assert len(fakes.resolved) == 1 and fakes.fix_records == []


# --- replay ---


async def test_a_history_written_before_verify_still_replays() -> None:
    """The workflow code of 0cf9b80 resolved an incident the moment the product reported
    success. A run that did so, and is still open or replayed after a deploy, must not hit a
    non-determinism error: `workflow.patched("verify-v2")` finds no marker in it and takes the
    old path (tests/fixtures/workflow_histories/make_pre_verify_history.py made the file)."""
    history = WorkflowHistory.from_json(
        "incident:pre-verify",
        json.loads((HISTORIES / "pre-verify-resolved.json").read_text(encoding="utf-8")),
    )
    await Replayer(workflows=[IncidentWorkflow]).replay_workflow(history)


async def test_a_history_written_now_replays(env: WorkflowEnvironment) -> None:
    """The verify path itself is deterministic: a failure, the retry and a pass replay."""
    fakes = VerifyFakes([STILL_BROKEN, PASSED_ON_RETRY], proposals=[NEEDS_APPROVAL] * 2)
    async with await run(env, fakes):
        handle = await start(env)
        await approve_next(env, fakes, 1)
        await approve_next(env, fakes, 2)
        assert await handle.result() == "resolved"
        history = await handle.fetch_history()

    await Replayer(workflows=[IncidentWorkflow]).replay_workflow(history)
