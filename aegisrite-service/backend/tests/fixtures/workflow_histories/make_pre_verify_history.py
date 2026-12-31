"""Records the history `pre-verify-resolved.json` that tests/test_verify_workflow.py replays (B6).

It must run against the incident workflow as it was BEFORE B6, because the point of the fixture is
a history written by code that did not know Verify: an incident whose approved action succeeded
and was resolved at once. Replayed under today's `IncidentWorkflow`, `workflow.patched("verify-v2")`
has no marker to find in it, so it must take the old path without a non-determinism error.

    git archive 0cf9b80 backend/app | tar -x -C /tmp/pre-verify
    cd backend   # of the current tree, for `tests.incident_helpers`
    PYTHONPATH=/tmp/pre-verify/backend:. \
        python tests/fixtures/workflow_histories/make_pre_verify_history.py

(Needs Core's test server, so Linux; the output is committed and this script is not part of the
suite.) The pre-B6 `app` package comes first on the path; nothing here imports `app.verify`.
"""

import asyncio
import json
import uuid
from datetime import timedelta
from pathlib import Path

from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.solution.types import SolutionOutcome, SolutionRequest
from app.solution.workflow import SolutionWorkflow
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
    Detection,
    ExecuteResult,
    FinishActionRequest,
    IncidentRef,
    IncidentWorkflowInput,
    PlanningStopRequest,
    PollResult,
    PrepareResult,
    ProposeRequest,
    ProposeResult,
    RecordDecisionRequest,
    RepeatRequest,
    ResolveRequest,
    TakeManuallyRequest,
)
from tests.incident_helpers import detection

OUT = Path(__file__).with_name("pre-verify-resolved.json")
INCIDENTS = "ritesync.incidents"
ACTIONS = lifecycle.actions_task_queue("RITESYNC")
NEEDS_APPROVAL = ProposeResult(
    recorded=True,
    outcome="NEEDS_APPROVAL",
    check=7,
    reason="supervised_auto_tier",
    wait=None,
    next_step=lifecycle.NEXT_REQUEST_APPROVAL,
)


class Fakes:
    def __init__(self) -> None:
        self.approvals: list[str] = []

    @activity.defn(name="create_incident")
    async def create_incident(self, first: Detection) -> IncidentRef:
        return IncidentRef(incident_id=str(uuid.uuid4()), grouping_window_seconds=900)

    @activity.defn(name="record_repeat")
    async def record_repeat(self, request: RepeatRequest) -> bool:
        return True

    @activity.defn(name="propose_action")
    async def propose_action(self, request: ProposeRequest) -> ProposeResult:
        return NEEDS_APPROVAL

    @activity.defn(name="planning_rounds_exhausted")
    async def planning_rounds_exhausted(self, request: PlanningStopRequest) -> None:
        return None

    @activity.defn(name="close_incident")
    async def close_incident(self, request: CloseIncidentRequest) -> None:
        return None

    @activity.defn(name="take_manually")
    async def take_manually(self, request: TakeManuallyRequest) -> bool:
        return True

    @activity.defn(name="resolve_incident")
    async def resolve_incident(self, request: ResolveRequest) -> None:
        return None

    @activity.defn(name="draft_solution")
    async def draft_solution(self, request: SolutionRequest) -> SolutionOutcome:
        return SolutionOutcome(recorded=True, reason="drafted", version=1, source="agent")

    @activity.defn(name="prepare_action")
    async def prepare_action(self, request: ActionRequest) -> PrepareResult:
        approval_id = f"approval-{request.attempt}"
        self.approvals.append(approval_id)
        return PrepareResult(
            status="ready",
            reason="prepared",
            action_run_id=f"run-{request.attempt}",
            approval=ApprovalWorkflowInput(
                approval_id=approval_id,
                barred=["system:aegis-planning"],
                escalate_after_seconds=4 * 3600,
                expire_after_seconds=24 * 3600,
            ),
            max_runtime_seconds=600,
            steps=1,
            approval_id=approval_id,
        )

    @activity.defn(name="execute_action")
    async def execute_action(self, ref: ActionRunRef) -> ExecuteResult:
        return ExecuteResult(status="started", reason="started", execution_id="exec-1")

    @activity.defn(name="poll_execution")
    async def poll_execution(self, ref: ActionRunRef) -> PollResult:
        return PollResult(status="succeeded")

    @activity.defn(name="finish_action")
    async def finish_action(self, request: FinishActionRequest) -> None:
        return None

    @activity.defn(name="record_approval_decision")
    async def record_approval_decision(self, request: RecordDecisionRequest) -> ApprovalOutcome:
        return ApprovalOutcome(
            state="approved",
            decided_by=request.decision.actor,
            reason=request.decision.reason,
            instruction=request.decision.instruction,
        )

    @activity.defn(name="escalate_approval")
    async def escalate_approval(self, approval_id: str) -> ApprovalOutcome:
        return ApprovalOutcome(state="pending", decided_by=None, reason="Waiting")

    @activity.defn(name="expire_approval")
    async def expire_approval(self, approval_id: str) -> ApprovalOutcome:
        return ApprovalOutcome(state="expired", decided_by=None, reason="Nobody decided")

    @activity.defn(name="cancel_approval")
    async def cancel_approval(self, request: ApprovalStateChange) -> ApprovalOutcome:
        return ApprovalOutcome(state="cancelled", decided_by=None, reason=request.reason)


async def main() -> None:
    fakes = Fakes()
    env = await WorkflowEnvironment.start_time_skipping()
    try:
        async with (
            Worker(
                env.client,
                task_queue=INCIDENTS,
                workflows=[IncidentWorkflow],
                activities=[
                    fakes.create_incident,
                    fakes.record_repeat,
                    fakes.propose_action,
                    fakes.planning_rounds_exhausted,
                    fakes.close_incident,
                    fakes.take_manually,
                    fakes.resolve_incident,
                ],
            ),
            Worker(
                env.client,
                task_queue=ACTIONS,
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
        ):
            first = detection(event_id="evt-pre-verify", occurred_at="2026-10-29T09:00:00+00:00")
            handle = await env.client.start_workflow(
                IncidentWorkflow.run,
                IncidentWorkflowInput(),
                id="incident:pre-verify",
                task_queue=INCIDENTS,
                start_signal="detection",
                start_signal_args=[first],
            )
            for _ in range(50):
                if fakes.approvals:
                    break
                await env.sleep(timedelta(seconds=1))
            await env.client.get_workflow_handle(
                lifecycle.approval_workflow_id(fakes.approvals[0])
            ).signal(
                "decision",
                ApprovalDecision(approve=True, actor="approver@aegis.test", reason="Looks right"),
            )
            assert await handle.result() == "resolved"
            history = await handle.fetch_history()
            OUT.write_text(json.dumps(history.to_json_dict(), indent=1) + "\n", encoding="utf-8")
            print("wrote", OUT, len(history.events), "events")  # noqa: T201
    finally:
        await env.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
