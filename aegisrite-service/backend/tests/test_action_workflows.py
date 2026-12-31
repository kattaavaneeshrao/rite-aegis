"""Approve and run, end to end through the real workflows, in Core's time-skipping test server.

IncidentWorkflow, ActionWorkflow and ApprovalWorkflow run together on their two task queues
with stand-in activities, so these cover how the workflows coordinate: approval, rejection,
escalation and expiry, the kill switch at the last check, precondition and product failures,
the time limit, first-decision-wins and closing during an approval. The activities themselves
are covered against PostgreSQL elsewhere.

Runs only when AEGIS_WORKFLOW_TESTS=1 (set in CI).
"""

import os
import uuid
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack
from datetime import timedelta

import pytest
from temporalio import activity
from temporalio.client import WorkflowHandle
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.solution.types import SolutionOutcome, SolutionRequest
from app.solution.workflow import SolutionWorkflow
from app.verify.types import (
    CancelVerifyRequest,
    DraftFixRequest,
    StartVerifyRequest,
    VerifyRequest,
    VerifyResult,
    VerifyStarted,
)
from app.workflows import lifecycle
from app.workflows.action import ActionWorkflow
from app.workflows.approval import ApprovalWorkflow
from app.workflows.incident import IncidentWorkflow
from app.workflows.types import (
    ActionRequest,
    ActionRunRef,
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalStateChange,
    ApprovalWorkflowInput,
    CloseIncidentRequest,
    CloseRequest,
    Detection,
    ExecuteResult,
    FinishActionRequest,
    IncidentRef,
    IncidentWorkflowInput,
    PlanningStopRequest,
    PlanRequest,
    PollResult,
    PrepareResult,
    ProposalRequest,
    ProposeRequest,
    ProposeResult,
    RecordDecisionRequest,
    RepeatRequest,
    ResolveRequest,
    TakeManuallyRequest,
)
from tests.incident_helpers import detection

pytestmark = pytest.mark.skipif(
    os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
    reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's test server",
)

INCIDENTS_QUEUE = "ritesync.incidents"
ACTIONS_QUEUE = lifecycle.actions_task_queue("RITESYNC")
WINDOW = 900
ESCALATE = 4 * 3600
EXPIRE = 24 * 3600
NEEDS_APPROVAL = ProposeResult(
    recorded=True,
    outcome="NEEDS_APPROVAL",
    check=7,
    reason="supervised_auto_tier",
    wait=None,
    next_step=lifecycle.NEXT_REQUEST_APPROVAL,
)
LOGGED = ProposeResult(
    recorded=True, outcome="NEEDS_APPROVAL", check=5, reason="action_not_allowed", wait=None
)
STARTED = ExecuteResult(status="started", reason="started", execution_id="exec-1")
RAISED_BY = "operator@aegis.test"


class Fakes:
    """Stand-in activities that record what the workflows asked for."""

    def __init__(
        self,
        *,
        proposals: list[ProposeResult] | None = None,
        executions: list[ExecuteResult] | None = None,
        polls: list[str] | None = None,
        steps: int = 1,
    ) -> None:
        self.steps = steps
        self.proposals = list(proposals or [])
        self.executions = list(executions or [])
        self.polls = list(polls or ["running", "succeeded"])
        self.proposed: list[int] = []
        self.requests: list[ProposeRequest] = []
        self.taken: list[TakeManuallyRequest] = []
        self.prepared: list[ActionRequest] = []
        self.decisions: list[ApprovalDecision] = []
        self.approval_ends: list[str] = []
        self.finished: list[FinishActionRequest] = []
        self.resolved: list[ResolveRequest] = []
        self.closed: list[CloseIncidentRequest] = []
        self.approval_ids: list[str] = []
        self.stops: list[PlanningStopRequest] = []
        self.verifications: list[StartVerifyRequest] = []
        self.fix_records: list[DraftFixRequest] = []

    # Incidents queue

    @activity.defn(name="create_incident")
    async def create_incident(self, first: Detection) -> IncidentRef:
        return IncidentRef(incident_id=str(uuid.uuid4()), grouping_window_seconds=WINDOW)

    @activity.defn(name="record_repeat")
    async def record_repeat(self, request: RepeatRequest) -> bool:
        return True

    @activity.defn(name="propose_action")
    async def propose_action(self, request: ProposeRequest) -> ProposeResult:
        self.proposed.append(request.decision_seq)
        self.requests.append(request)
        return self.proposals.pop(0) if self.proposals else LOGGED

    @activity.defn(name="planning_rounds_exhausted")
    async def planning_rounds_exhausted(self, request: PlanningStopRequest) -> None:
        self.stops.append(request)

    @activity.defn(name="close_incident")
    async def close_incident(self, request: CloseIncidentRequest) -> None:
        self.closed.append(request)

    @activity.defn(name="take_manually")
    async def take_manually(self, request: TakeManuallyRequest) -> bool:
        self.taken.append(request)
        return True

    @activity.defn(name="resolve_incident")
    async def resolve_incident(self, request: ResolveRequest) -> None:
        self.resolved.append(request)

    @activity.defn(name="draft_solution")
    async def draft_solution(self, request: SolutionRequest) -> SolutionOutcome:
        return SolutionOutcome(recorded=True, reason="drafted", version=1, source="agent")

    # Verify (Aegis v2 B6): every verification here passes at once; tests/test_verify_workflow.py
    # covers the failing ones.

    @activity.defn(name="start_verification")
    async def start_verification(self, request: StartVerifyRequest) -> VerifyStarted:
        self.verifications.append(request)
        return VerifyStarted(started=True, verification_id="v-1", attempt=1, window_seconds=60)

    @activity.defn(name="run_verification")
    async def run_verification(self, request: VerifyRequest) -> VerifyResult:
        return VerifyResult(state="verified", attempt=1, next="resolved")

    @activity.defn(name="cancel_verification")
    async def cancel_verification(self, request: CancelVerifyRequest) -> bool:
        return True

    @activity.defn(name="draft_fix_record")
    async def draft_fix_record(self, request: DraftFixRequest) -> bool:
        self.fix_records.append(request)
        return True

    # Actions queue

    @activity.defn(name="prepare_action")
    async def prepare_action(self, request: ActionRequest) -> PrepareResult:
        self.prepared.append(request)
        approval_id = f"approval-{len(self.prepared)}"
        if request.needs_approval:
            self.approval_ids.append(approval_id)
        return PrepareResult(
            status="ready",
            reason="prepared",
            action_run_id=f"run-{request.attempt}",
            approval=ApprovalWorkflowInput(
                approval_id=approval_id,
                barred=["system:aegis-planning", RAISED_BY],
                escalate_after_seconds=ESCALATE,
                expire_after_seconds=EXPIRE,
            )
            if request.needs_approval
            else None,
            max_runtime_seconds=600,
            steps=self.steps,
            approval_id=approval_id if request.needs_approval else request.approval_id,
        )

    @activity.defn(name="execute_action")
    async def execute_action(self, ref: ActionRunRef) -> ExecuteResult:
        return self.executions.pop(0) if self.executions else STARTED

    @activity.defn(name="poll_execution")
    async def poll_execution(self, ref: ActionRunRef) -> PollResult:
        return PollResult(status=self.polls.pop(0) if self.polls else "running")

    @activity.defn(name="finish_action")
    async def finish_action(self, request: FinishActionRequest) -> None:
        self.finished.append(request)

    @activity.defn(name="record_approval_decision")
    async def record_approval_decision(self, request: RecordDecisionRequest) -> ApprovalOutcome:
        self.decisions.append(request.decision)
        state = "approved" if request.decision.approve else "rejected"
        return ApprovalOutcome(
            state=state,
            decided_by=request.decision.actor,
            reason=request.decision.reason,
            instruction=request.decision.instruction,
        )

    @activity.defn(name="escalate_approval")
    async def escalate_approval(self, approval_id: str) -> ApprovalOutcome:
        self.approval_ends.append("escalated")
        return ApprovalOutcome(state="pending", decided_by=None, reason="Waiting")

    @activity.defn(name="expire_approval")
    async def expire_approval(self, approval_id: str) -> ApprovalOutcome:
        self.approval_ends.append("expired")
        return ApprovalOutcome(state="expired", decided_by=None, reason="Nobody decided")

    @activity.defn(name="cancel_approval")
    async def cancel_approval(self, request: ApprovalStateChange) -> ApprovalOutcome:
        self.approval_ends.append("cancelled")
        return ApprovalOutcome(state="cancelled", decided_by=None, reason=request.reason)


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    environment = await WorkflowEnvironment.start_time_skipping()
    try:
        yield environment
    finally:
        await environment.shutdown()


def workers(env: WorkflowEnvironment, fakes: Fakes) -> list[Worker]:
    return [
        Worker(
            env.client,
            task_queue=INCIDENTS_QUEUE,
            workflows=[IncidentWorkflow],
            activities=[
                fakes.create_incident,
                fakes.record_repeat,
                fakes.propose_action,
                fakes.planning_rounds_exhausted,
                fakes.close_incident,
                fakes.resolve_incident,
                fakes.take_manually,
                fakes.start_verification,
                fakes.run_verification,
                fakes.cancel_verification,
                fakes.draft_fix_record,
            ],
        ),
        Worker(
            env.client,
            task_queue=ACTIONS_QUEUE,
            workflows=[ActionWorkflow, ApprovalWorkflow],
            activities=[
                fakes.prepare_action,
                fakes.execute_action,
                fakes.poll_execution,
                fakes.finish_action,
                fakes.record_approval_decision,
                fakes.escalate_approval,
                fakes.expire_approval,
                fakes.cancel_approval,
            ],
        ),
        Worker(
            env.client,
            task_queue=lifecycle.solutions_task_queue("RITESYNC"),
            workflows=[SolutionWorkflow],
            activities=[fakes.draft_solution],
        ),
    ]


async def start(env: WorkflowEnvironment) -> WorkflowHandle[IncidentWorkflow, str]:
    first = detection()
    return await env.client.start_workflow(
        IncidentWorkflow.run,
        IncidentWorkflowInput(),
        id=lifecycle.incident_workflow_id("RITESYNC", "LOCAL_STACK", "F01", first.entity),
        task_queue=INCIDENTS_QUEUE,
        start_signal="detection",
        start_signal_args=[first],
    )


async def wait_for_approval(env: WorkflowEnvironment, fakes: Fakes, n: int = 1) -> str:
    """Let the workflows run until approval n is open; return its workflow id."""
    for _ in range(50):
        if len(fakes.approval_ids) >= n:
            break
        await env.sleep(timedelta(seconds=1))
    approval_id = fakes.approval_ids[n - 1]
    return lifecycle.approval_workflow_id(approval_id)


async def decide(
    env: WorkflowEnvironment,
    workflow_id: str,
    *,
    approve: bool,
    actor: str,
    instruction: str = "",
) -> None:
    await env.client.get_workflow_handle(workflow_id).signal(
        "decision",
        ApprovalDecision(
            approve=approve, actor=actor, reason="Looks right", instruction=instruction
        ),
    )


async def run(env: WorkflowEnvironment, fakes: Fakes) -> AsyncExitStack:
    stack = AsyncExitStack()
    for worker in workers(env, fakes):
        await stack.enter_async_context(worker)
    return stack


async def test_approved_action_runs_is_verified_and_resolves_the_incident(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await decide(env, approval, approve=True, actor="approver@aegis.test")
        assert await handle.result() == "resolved"

    [prepared] = fakes.prepared
    assert (prepared.attempt, prepared.needs_approval) == (1, True)
    [decision] = fakes.decisions
    assert decision.actor == "approver@aegis.test"
    [finished] = fakes.finished
    assert (finished.result, finished.reason) == ("verified", "product_reported_success")
    [resolved] = fakes.resolved
    assert resolved.action_run_id == "run-1"
    assert fakes.closed == []
    # B6: the success went through Verify before the incident was resolved, and a fix record
    # was drafted.
    [verifying] = fakes.verifications
    assert verifying.action_run_id == "run-1"
    assert [r.verification_id for r in fakes.fix_records] == ["v-1"]


async def test_a_decision_without_a_reason_is_ignored_and_a_later_one_counts(
    env: WorkflowEnvironment,
) -> None:
    """Review S1-01: recording "   " would fail the database's check and retry for ever, so the
    workflow ignores it and keeps waiting; the next decision with a reason is recorded."""
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await env.client.get_workflow_handle(approval).signal(
            "decision", ApprovalDecision(approve=True, actor="approver@aegis.test", reason="   ")
        )
        await env.sleep(timedelta(seconds=5))
        assert fakes.decisions == []
        await decide(env, approval, approve=True, actor="approver@aegis.test")
        assert await handle.result() == "resolved"

    [decision] = fakes.decisions
    assert decision.reason == "Looks right"


async def test_a_rejection_keeps_the_incident_open_for_people(env: WorkflowEnvironment) -> None:
    """G28: rejected, the incident stays open past its quiet window; someone asks for another
    proposal, which they caused and so can't approve (G30), or closes it."""
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await decide(env, approval, approve=False, actor="approver@aegis.test")
        await env.sleep(timedelta(hours=2))
        assert fakes.closed == [] and fakes.proposed == [1]

        await handle.signal(
            "repropose",
            ProposalRequest(actor="operator2@aegis.test", actor_type="user", reason="Load moved"),
        )
        await wait_for_approval(env, fakes, 2)
        assert fakes.proposed == [1, 2]
        asked = fakes.requests[1]
        assert (asked.requested_by, asked.caused_by, asked.reason) == (
            "operator2@aegis.test",
            "asked",
            "Load moved",
        )
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Done by hand"),
        )
        assert await handle.result() == "closed"

    assert [f.result for f in fakes.finished] == ["rejected", "cancelled"]
    [closed] = fakes.closed
    assert closed.close_reason == "closed_by_user"


# --- Aegis v2 B4: Planning (workflow.patched "planning-v2") ------------------------------------


async def test_a_rejection_with_an_instruction_plans_again_and_a_person_sees_the_new_plan(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await decide(
            env,
            approval,
            approve=False,
            actor="approver@aegis.test",
            instruction="Run an initial load instead",
        )
        second = await wait_for_approval(env, fakes, 2)  # the new plan asks a person again
        assert second != approval and fakes.proposed == [1, 2]
        first_request, replan = fakes.requests
        assert (first_request.planning_v2, first_request.round, first_request.instruction) == (
            True,
            1,
            None,
        )
        assert (replan.planning_v2, replan.round, replan.instruction) == (
            True,
            2,
            "Run an initial load instead",
        )
        # The person who rejected it caused the new proposal, so they can't approve it (G30).
        assert (replan.requested_by, replan.requested_by_type, replan.caused_by) == (
            "approver@aegis.test",
            "user",
            "replan",
        )
        await decide(env, second, approve=True, actor="approver2@aegis.test")
        assert await handle.result() == "resolved"

    assert [f.result for f in fakes.finished] == ["rejected", "verified"]
    assert fakes.stops == [] and fakes.closed == []


async def test_a_rejection_without_an_instruction_does_not_plan_again(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await decide(env, approval, approve=False, actor="approver@aegis.test")
        await env.sleep(timedelta(hours=2))
        assert fakes.proposed == [1] and fakes.closed == []
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Done by hand"),
        )
        assert await handle.result() == "closed"


async def test_planning_stops_after_three_rounds_and_waits_for_people(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL, NEEDS_APPROVAL, NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        for n in (1, 2, 3):
            approval = await wait_for_approval(env, fakes, n)
            await decide(
                env, approval, approve=False, actor="approver@aegis.test", instruction=f"Try {n}"
            )
        await env.sleep(timedelta(hours=3))

        # Round 3's rejection ended Planning: no fourth plan, the stop is recorded, and the
        # incident stays open past its quiet window.
        assert fakes.proposed == [1, 2, 3]
        assert [r.round for r in fakes.requests] == [1, 2, 3]
        [stop] = fakes.stops
        assert (stop.round, stop.actor, stop.instruction) == (3, "approver@aegis.test", "Try 3")
        assert fakes.closed == []

        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Done by hand"),
        )
        assert await handle.result() == "closed"
    assert [f.result for f in fakes.finished] == ["rejected"] * 3


async def test_a_code_change_needed_waits_for_people_past_the_quiet_window(
    env: WorkflowEnvironment,
) -> None:
    code_change = ProposeResult(
        recorded=True,
        outcome="NO_ACTION",
        check=0,
        reason="code_change_needed",
        wait=lifecycle.WAIT_PEOPLE,
        plan_kind="code_change_needed",
    )
    fakes = Fakes(proposals=[code_change])
    async with await run(env, fakes):
        handle = await start(env)
        await env.sleep(timedelta(hours=3))  # far past the 15 minute window
        assert fakes.closed == [] and fakes.proposed == [1] and fakes.prepared == []
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Fixed in 10.4"),
        )
        assert await handle.result() == "closed"
    [closed] = fakes.closed
    assert closed.close_reason == "closed_by_user"


async def test_no_plan_closes_when_quiet_like_any_logged_incident(
    env: WorkflowEnvironment,
) -> None:
    no_plan = ProposeResult(
        recorded=True,
        outcome="NO_ACTION",
        check=0,
        reason="no_plan",
        wait=None,
        plan_kind="no_plan",
    )
    fakes = Fakes(proposals=[no_plan])
    async with await run(env, fakes):
        handle = await start(env)
        assert await handle.result() == "closed"
    [closed] = fakes.closed
    assert closed.close_reason == "fault_cleared"


async def test_unanswered_approval_escalates_then_expires(env: WorkflowEnvironment) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        await wait_for_approval(env, fakes)
        await env.sleep(timedelta(hours=4, minutes=1))
        assert fakes.approval_ends == ["escalated"]
        await env.sleep(timedelta(hours=20))
        assert fakes.approval_ends == ["escalated", "expired"]
        # Expired: the incident is watched again and closes once quiet (decision E6).
        assert await handle.result() == "closed"

    assert [f.result for f in fakes.finished] == ["expired"]
    [closed] = fakes.closed
    assert closed.close_reason == "fault_cleared"


async def test_kill_switch_at_the_last_check_holds_until_released(
    env: WorkflowEnvironment,
) -> None:
    refused = ExecuteResult(status="refused", reason="killswitch", wait=lifecycle.WAIT_KILLSWITCH)
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL], executions=[refused])
    async with await run(env, fakes):
        handle = await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        await env.sleep(timedelta(minutes=5))
        assert [f.result for f in fakes.finished] == ["refused"]
        assert fakes.proposed == [1]

        await handle.signal(lifecycle.WAIT_KILLSWITCH)
        # Re-evaluated: a new proposal, a new attempt and a new approval.
        second = await wait_for_approval(env, fakes, 2)
        assert fakes.proposed == [1, 2]
        assert [p.attempt for p in fakes.prepared] == [1, 2]
        await decide(env, second, approve=True, actor="a@aegis.test")
        assert await handle.result() == "resolved"


async def test_precondition_failing_at_the_last_check_retries_after_a_minute(
    env: WorkflowEnvironment,
) -> None:
    failed = ExecuteResult(status="precondition_failed", reason="precondition_failed")
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL], executions=[failed])
    async with await run(env, fakes):
        handle = await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        await env.sleep(timedelta(seconds=30))
        assert fakes.proposed == [1]
        await env.sleep(timedelta(seconds=45))
        assert fakes.proposed == [1, 2]
        await decide(
            env, await wait_for_approval(env, fakes, 2), approve=True, actor="a@aegis.test"
        )
        assert await handle.result() == "resolved"


async def test_a_failed_action_waits_for_people(env: WorkflowEnvironment) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL], polls=["running", "failed"])
    async with await run(env, fakes):
        handle = await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        # Far past the quiet window: a failed incident doesn't close by itself.
        await env.sleep(timedelta(hours=2))
        assert fakes.closed == []
        assert fakes.proposed == [1]
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator2@aegis.test", actor_type="user", reason="Fixed by DBA"),
        )
        assert await handle.result() == "closed"

    assert [(f.result, f.reason) for f in fakes.finished] == [
        ("failed", "product_reported_failure")
    ]
    assert fakes.closed[0].close_reason == "closed_by_user"


async def test_an_action_running_past_its_time_limit_fails(env: WorkflowEnvironment) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL], polls=["running"] * 1000)
    async with await run(env, fakes):
        await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        await env.sleep(timedelta(minutes=11))

    assert [(f.result, f.reason) for f in fakes.finished] == [("failed", "timed_out")]


async def test_the_first_decision_wins_and_barred_people_are_ignored(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await decide(env, approval, approve=True, actor=RAISED_BY)  # raised the incident
        await decide(env, approval, approve=True, actor=RAISED_BY.upper())  # in any case (E2E-04)
        await decide(env, approval, approve=False, actor="first@aegis.test")
        await env.sleep(timedelta(minutes=1))
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator2@aegis.test", actor_type="user", reason="Rejected"),
        )
        assert await handle.result() == "closed"

    assert [d.actor for d in fakes.decisions] == ["first@aegis.test"]
    assert [f.result for f in fakes.finished] == ["rejected"]


async def test_closing_while_awaiting_approval_cancels_the_approval(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        await wait_for_approval(env, fakes)
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator2@aegis.test", actor_type="user", reason="Not needed"),
        )
        assert await handle.result() == "closed"

    assert fakes.approval_ends == ["cancelled"]
    assert [f.result for f in fakes.finished] == ["cancelled"]
    [closed] = fakes.closed
    assert (closed.close_reason, closed.reason) == ("closed_by_user", "Not needed")


async def test_without_execution_the_incident_behaves_as_in_phase_1(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[LOGGED])
    async with await run(env, fakes):
        handle = await start(env)
        assert await handle.result() == "closed"
    assert fakes.prepared == []
    assert fakes.closed[0].close_reason == "fault_cleared"


# --- plans of several steps (story 21, decision G22) -------------------------------------------


async def test_a_plan_runs_its_steps_in_order_under_one_approval(
    env: WorkflowEnvironment,
) -> None:
    """F04: remove the leftover data model, then an initial load; approved once."""
    fakes = Fakes(
        proposals=[NEEDS_APPROVAL], steps=2, polls=["running", "succeeded", "running", "succeeded"]
    )
    async with await run(env, fakes):
        handle = await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        assert await handle.result() == "resolved"

    assert [(p.attempt, p.step, p.needs_approval, p.approval_id) for p in fakes.prepared] == [
        (1, 0, True, None),
        (2, 1, False, "approval-1"),
    ]
    assert [p.decision_seq for p in fakes.prepared] == [1, 1]  # both steps of one proposal
    assert len(fakes.decisions) == 1
    assert [f.result for f in fakes.finished] == ["verified", "verified"]
    [resolved] = fakes.resolved
    assert resolved.action_run_id == "run-2"  # resolved only after the last step


async def test_a_failing_later_step_stops_the_plan_for_people(env: WorkflowEnvironment) -> None:
    fakes = Fakes(
        proposals=[NEEDS_APPROVAL], steps=2, polls=["running", "succeeded", "running", "failed"]
    )
    async with await run(env, fakes):
        handle = await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        await env.sleep(timedelta(hours=2))
        assert fakes.resolved == [] and fakes.closed == []
        assert fakes.proposed == [1]  # not proposed again
        await handle.signal(
            "close_requested",
            CloseRequest(
                actor="operator2@aegis.test", actor_type="user", reason="Reloaded by hand"
            ),
        )
        assert await handle.result() == "closed"

    assert [f.result for f in fakes.finished] == ["verified", "failed"]


async def test_a_later_step_whose_precondition_fails_is_not_proposed_again_from_the_start(
    env: WorkflowEnvironment,
) -> None:
    failed = ExecuteResult(status="precondition_failed", reason="precondition_failed")
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL], steps=2, executions=[STARTED, failed])
    async with await run(env, fakes):
        await start(env)
        await decide(env, await wait_for_approval(env, fakes), approve=True, actor="a@aegis.test")
        await env.sleep(timedelta(minutes=10))
        # The first step already ran: running it again isn't the fix, so people look.
        assert fakes.proposed == [1]
        assert [p.step for p in fakes.prepared] == [0, 1]

    assert [f.result for f in fakes.finished] == ["verified", "precondition_failed"]


async def test_a_plan_asked_for_while_an_approval_is_pending_waits_for_it(
    env: WorkflowEnvironment,
) -> None:
    fakes = Fakes(proposals=[NEEDS_APPROVAL, NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        approval = await wait_for_approval(env, fakes)
        await handle.signal(
            "propose_solution_plan",
            PlanRequest(actor="operator2@aegis.test", actor_type="user", version=1, reason="This"),
        )
        await env.sleep(timedelta(minutes=5))
        assert fakes.proposed == [1]  # no second action beside the first
        await decide(env, approval, approve=False, actor="a@aegis.test")
        # Rejected, the incident stays open (G28), so the plan asked for is proposed now.
        await wait_for_approval(env, fakes, 2)
        assert fakes.proposed == [1, 2]
        assert fakes.requests[1].solution_version == 1
        await handle.signal(
            "close_requested",
            CloseRequest(actor="operator@aegis.test", actor_type="user", reason="Done"),
        )
        assert await handle.result() == "closed"
    assert len(fakes.prepared) == 2


async def test_do_it_myself_cancels_the_approval_and_done_closes_it_as_a_manual_fix(
    env: WorkflowEnvironment,
) -> None:
    """G31: taken on by hand, nothing runs meanwhile; Done closes it with the note."""
    fakes = Fakes(proposals=[NEEDS_APPROVAL])
    async with await run(env, fakes):
        handle = await start(env)
        await wait_for_approval(env, fakes)
        await handle.signal(
            "do_it_myself",
            CloseRequest(actor="dba@aegis.test", actor_type="user", reason="Needs a DBA"),
        )
        await env.sleep(timedelta(hours=2))  # far past the quiet window
        assert fakes.approval_ends == ["cancelled"] and fakes.closed == []
        [taken] = fakes.taken
        assert (taken.actor, taken.reason) == ("dba@aegis.test", "Needs a DBA")
        await handle.signal(
            "manual_done",
            CloseRequest(actor="dba@aegis.test", actor_type="user", reason="Rebuilt the index"),
        )
        assert await handle.result() == "closed"

    assert [f.result for f in fakes.finished] == ["cancelled"]
    [closed] = fakes.closed
    assert (closed.close_reason, closed.reason, closed.actor) == (
        "manual_fix",
        "Rebuilt the index",
        "dba@aegis.test",
    )
