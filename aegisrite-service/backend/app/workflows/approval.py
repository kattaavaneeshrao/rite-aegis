"""ApprovalWorkflow: one per approval request, `approval:<id>` (TRD 6.3, BRD 6.5).

It waits for a person's decision, which the API sends as the `decision` signal after checking
the decider's role, recent sign-in and reason. The first decision recorded wins: the recording
activity changes the approval only while it is still pending, so a second decision, or one
racing the expiry timer, changes nothing. Nobody in `barred` may decide (no self-approval).

Escalation and expiry follow decision E6. A `cancel` signal (the incident was closed) ends a
pending approval. The workflow doesn't know what is being approved, so later phases can reuse
it for mode changes and code-fix hand-offs.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.workflows.types import (
        ApprovalDecision,
        ApprovalOutcome,
        ApprovalStateChange,
        ApprovalWorkflowInput,
        RecordDecisionRequest,
    )

ACTIVITY_TIMEOUT = timedelta(seconds=30)
MIN_REASON = 3  # the approvals table's check on decision_reason
# Recording retries until the database is back; giving up would lose a person's decision.
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=0,
)


@workflow.defn(name="ApprovalWorkflow")
class ApprovalWorkflow:
    def __init__(self) -> None:
        self._decisions: list[ApprovalDecision] = []
        self._cancel: str | None = None

    @workflow.signal(name="decision")
    def decision(self, decision: ApprovalDecision) -> None:
        self._decisions.append(decision)

    @workflow.signal(name="cancel")
    def cancel(self, reason: str) -> None:
        if self._cancel is None:
            self._cancel = reason

    @workflow.run
    async def run(self, request: ApprovalWorkflowInput) -> ApprovalOutcome:
        started = workflow.now()
        escalate_at = started + timedelta(seconds=request.escalate_after_seconds)
        expire_at = started + timedelta(seconds=request.expire_after_seconds)
        escalated = False

        while True:
            deadline = expire_at if escalated else escalate_at
            timeout = max((deadline - workflow.now()).total_seconds(), 0.001)
            try:
                await workflow.wait_condition(self._has_news, timeout=timeout)
            except TimeoutError:
                if not escalated:
                    escalated = True
                    outcome = await self._activity("escalate_approval", request.approval_id)
                    if outcome.state != "pending":
                        return outcome
                    continue
                return await self._activity("expire_approval", request.approval_id)

            if self._decisions:
                decision = self._decisions.pop(0)
                if decision.actor in request.barred or (
                    # E-mail case doesn't make a different person (review E2E-04).
                    decision.actor.lower() in {name.lower() for name in request.barred}
                    and workflow.patched("barred-any-case-v1")
                ):
                    # The API refuses this already; a decision that got through anyway is ignored.
                    workflow.logger.warning(
                        "Ignored a decision on approval %s by %s, who may not decide it",
                        request.approval_id,
                        decision.actor,
                    )
                    continue
                if len(decision.reason.strip()) < MIN_REASON and workflow.patched(
                    "decision-reason-check-v1"
                ):
                    # The database refuses it, so recording would be retried for ever and the
                    # approval would never expire (review S1-01). The API refuses it already.
                    workflow.logger.warning(
                        "Ignored a decision on approval %s without a reason", request.approval_id
                    )
                    continue
                return await self._activity(
                    "record_approval_decision",
                    RecordDecisionRequest(approval_id=request.approval_id, decision=decision),
                )

            reason = self._cancel or "Cancelled"
            return await self._activity(
                "cancel_approval",
                ApprovalStateChange(approval_id=request.approval_id, reason=reason),
            )

    def _has_news(self) -> bool:
        return bool(self._decisions) or self._cancel is not None

    @staticmethod
    async def _activity(name: str, arg: object) -> ApprovalOutcome:
        outcome: ApprovalOutcome = await workflow.execute_activity(
            name,
            arg,
            result_type=ApprovalOutcome,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        return outcome
