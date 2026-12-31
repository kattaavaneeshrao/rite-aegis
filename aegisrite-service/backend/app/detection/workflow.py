"""DetectionWorkflow: one per candidate group, deciding each candidate (story 08, decision G7).

Started or signalled by the candidates consumer, with id `detect:<product>:<env>:<group_key>`, so
candidates that belong together are decided in one place. For each candidate:

1. `classify_candidate`: the Detect agent, limited to the agent timeout (30 s). It is not
   deployed until story 12; a paused, slow or failing agent leaves the decision to the fallback.
2. `apply_decision`: the agent's decision when it gave one, otherwise the fallback's; it opens
   the incident (or a repeat on the open one) and records the decision and its audit block.

The workflow ends after `idle_seconds` without a candidate. It does no I/O itself (TRD 6.1); a
change here after release must use workflow.patched().
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.detection.types import (
        AgentVerdict,
        CandidateRef,
        DecideRequest,
        DecisionResult,
        DetectionInput,
    )

# Recording a decision retries until the database and Core are back: giving up would lose the
# candidate. A refusal (unknown rule or environment) is a decision, not an error.
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=0,
)
APPLY_TIMEOUT = timedelta(seconds=30)


@workflow.defn(name="DetectionWorkflow")
class DetectionWorkflow:
    def __init__(self) -> None:
        self._pending: list[CandidateRef] = []

    @workflow.signal(name="candidate")
    def candidate(self, ref: CandidateRef) -> None:
        self._pending.append(ref)

    @workflow.run
    async def run(self, start: DetectionInput) -> str:
        self._pending = [*start.pending, *self._pending]
        decided = 0
        while True:
            try:
                await workflow.wait_condition(
                    lambda: bool(self._pending), timeout=timedelta(seconds=start.idle_seconds)
                )
            except TimeoutError:
                break
            ref = self._pending.pop(0)
            verdict = await self._classify(ref, start.agent_timeout_seconds)
            await workflow.execute_activity(
                "apply_decision",
                DecideRequest(candidate=ref, verdict=verdict),
                result_type=DecisionResult,
                start_to_close_timeout=APPLY_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            decided += 1
            if workflow.info().is_continue_as_new_suggested():
                await workflow.wait_condition(workflow.all_handlers_finished)
                workflow.continue_as_new(
                    DetectionInput(
                        start.product,
                        start.idle_seconds,
                        start.agent_timeout_seconds,
                        self._pending,
                    )
                )
        await workflow.wait_condition(workflow.all_handlers_finished)
        if self._pending:
            # Candidates that arrived as the group went idle start its next run.
            workflow.continue_as_new(
                DetectionInput(
                    start.product, start.idle_seconds, start.agent_timeout_seconds, self._pending
                )
            )
        return f"decided {decided}"

    async def _classify(self, ref: CandidateRef, timeout_seconds: int) -> AgentVerdict:
        try:
            verdict: AgentVerdict = await workflow.execute_activity(
                "classify_candidate",
                ref,
                result_type=AgentVerdict,
                start_to_close_timeout=timedelta(seconds=timeout_seconds),
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            return verdict
        except ActivityError:
            # Slow, failing or unreachable: the fallback decides (P2-05).
            return AgentVerdict(available=False, reason="slow or unavailable")
