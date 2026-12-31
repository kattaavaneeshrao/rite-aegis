"""ActionWorkflow: one attempt to run one step of an incident's plan,
`action:<incident>:<attempt>`.

A plan of several steps (story 21, G22) runs one ActionWorkflow per step, in order: step 0
waits for the plan's approval; each later step runs under it, started by the incident after
the step before was verified.

A child of the incident's workflow, on the product's actions queue (TRD 6.3, 7.2). It:
1. prepares the action: takes the entity lock, fills the parameters, checks the precondition
   and, when a person must approve, opens the approval;
2. waits for the ApprovalWorkflow, its own child, to end;
3. executes: one activity checks the gate again with live state, re-checks the precondition,
   signs a single-use token and calls the product (TRD 6.4). Anything but RUN means no call;
4. polls the product until it reports success or failure, or the time limit passes;
5. records how it ended and hands the result back to the incident.

A `stop` signal (the incident is being closed) cancels a pending approval. Once the product
has been called the action can't be recalled, so `stop` is then ignored and the action is
followed to its end. The workflow never fails: an activity that gives up becomes a failed
action, which people look at.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ChildWorkflowError

with workflow.unsafe.imports_passed_through():
    from app.workflows import lifecycle
    from app.workflows.approval import ApprovalWorkflow
    from app.workflows.types import (
        ActionOutcome,
        ActionRequest,
        ActionRunRef,
        ApprovalOutcome,
        ExecuteResult,
        FinishActionRequest,
        PollResult,
        PrepareResult,
    )

ACTIVITY_TIMEOUT = timedelta(seconds=30)
# The executor's call includes the gate, the precondition and the product, each with its
# own timeout from .env, so it gets longer.
EXECUTE_TIMEOUT = timedelta(seconds=60)
POLL_INTERVAL = timedelta(seconds=5)
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=0,
)
# Calls to the product retry a few times with the same idempotency key, then the action fails
# and people look at it (retries with backoff as a policy arrive in P4).
PRODUCT_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(seconds=30),
    maximum_attempts=5,
)


@workflow.defn(name="ActionWorkflow")
class ActionWorkflow:
    def __init__(self) -> None:
        self._stop: str | None = None
        self._step = 0
        self._steps = 1
        self._approval_id: str | None = None

    @workflow.signal(name="stop")
    def stop(self, reason: str) -> None:
        if self._stop is None:
            self._stop = reason

    @workflow.run
    async def run(self, request: ActionRequest) -> ActionOutcome:
        prepared = await workflow.execute_activity(
            "prepare_action",
            request,
            result_type=PrepareResult,
            start_to_close_timeout=EXECUTE_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        self._step, self._steps = request.step, prepared.steps
        self._approval_id = prepared.approval_id
        if prepared.status != "ready" or prepared.action_run_id is None:
            return ActionOutcome(
                result=prepared.status,
                reason=prepared.reason,
                step=self._step,
                steps=self._steps,
            )
        run_id = prepared.action_run_id

        if prepared.approval is not None:
            decided = await self._await_approval(prepared)
            if decided.state != "approved":
                result = lifecycle.APPROVAL_TO_ACTION_RESULT.get(
                    decided.state, lifecycle.ACTION_CANCELLED
                )
                return await self._finish(
                    run_id,
                    result,
                    decided.reason,
                    decided_by=decided.decided_by,
                    instruction=decided.instruction,
                )
        elif self._stop is not None:
            return await self._finish(run_id, lifecycle.ACTION_CANCELLED, self._stop)

        try:
            started = await workflow.execute_activity(
                "execute_action",
                ActionRunRef(action_run_id=run_id),
                result_type=ExecuteResult,
                start_to_close_timeout=EXECUTE_TIMEOUT,
                retry_policy=PRODUCT_RETRY,
            )
        except ActivityError:
            workflow.logger.warning("Action run %s: the product could not be called", run_id)
            return await self._finish(run_id, lifecycle.ACTION_FAILED, "product_unreachable")
        if started.status != "started":
            return await self._finish(run_id, started.status, started.reason, wait=started.wait)

        deadline = workflow.now() + timedelta(seconds=prepared.max_runtime_seconds)
        while True:
            await workflow.sleep(POLL_INTERVAL)
            try:
                polled = await workflow.execute_activity(
                    "poll_execution",
                    ActionRunRef(action_run_id=run_id),
                    result_type=PollResult,
                    start_to_close_timeout=ACTIVITY_TIMEOUT,
                    retry_policy=PRODUCT_RETRY,
                )
            except ActivityError:
                return await self._finish(run_id, lifecycle.ACTION_FAILED, "product_unreachable")
            if polled.status == "succeeded":
                return await self._finish(
                    run_id, lifecycle.ACTION_VERIFIED, "product_reported_success"
                )
            if polled.status == "failed":
                return await self._finish(
                    run_id, lifecycle.ACTION_FAILED, "product_reported_failure"
                )
            if workflow.now() >= deadline:
                return await self._finish(run_id, lifecycle.ACTION_FAILED, "timed_out")

    async def _await_approval(self, prepared: PrepareResult) -> ApprovalOutcome:
        """Wait for the approval to end, cancelling it if the incident is closed meanwhile."""
        if prepared.approval is None:
            raise RuntimeError("an action awaiting approval has no approval")
        approval = await workflow.start_child_workflow(
            ApprovalWorkflow.run,
            prepared.approval,
            id=lifecycle.approval_workflow_id(prepared.approval.approval_id),
            task_queue=workflow.info().task_queue,
        )
        cancel_sent = False
        while not approval.done():

            def ready(sent: bool = cancel_sent) -> bool:
                return approval.done() or (self._stop is not None and not sent)

            await workflow.wait_condition(ready)
            if self._stop is not None and not cancel_sent and not approval.done():
                await approval.signal(ApprovalWorkflow.cancel, self._stop)
                cancel_sent = True
        try:
            return approval.result()
        except ChildWorkflowError:
            workflow.logger.exception("Approval %s failed", prepared.approval.approval_id)
            return ApprovalOutcome(state="cancelled", decided_by=None, reason="approval_failed")

    async def _finish(
        self,
        run_id: str,
        result: str,
        reason: str,
        *,
        wait: str | None = None,
        decided_by: str | None = None,
        instruction: str = "",
    ) -> ActionOutcome:
        await workflow.execute_activity(
            "finish_action",
            FinishActionRequest(action_run_id=run_id, result=result, reason=reason, wait=wait),
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        return ActionOutcome(
            result=result,
            reason=reason,
            wait=wait,
            action_run_id=run_id,
            decided_by=decided_by,
            step=self._step,
            steps=self._steps,
            approval_id=self._approval_id,
            instruction=instruction,
        )
