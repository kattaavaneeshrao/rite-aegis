"""SolutionWorkflow: draft an incident's solution, `solution:<incident>:<trigger>` (story 22);
and ChatTurnWorkflow: one turn of talking it through (story 27a).

A child of the incident's workflow, on the product's `<product>.solutions` queue, started when
the incident opens as Open or a Suspected one is confirmed (G25). The incident doesn't wait for
it: the parent abandons it on close, and the proposal never depends on it.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.solution.types import (
        ChatTurnOutcome,
        ChatTurnRequest,
        SolutionOutcome,
        SolutionRequest,
    )

# Above SOLUTION_BUDGET_SECONDS (at most 120), which the activity keeps to by itself.
ACTIVITY_TIMEOUT = timedelta(seconds=150)
# The activity never fails for the model or kb; a retry is for the database.
RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=5),
    backoff_coefficient=2.0,
    maximum_interval=timedelta(minutes=1),
    maximum_attempts=3,
)


@workflow.defn(name="SolutionWorkflow")
class SolutionWorkflow:
    @workflow.run
    async def run(self, request: SolutionRequest) -> SolutionOutcome:
        outcome: SolutionOutcome = await workflow.execute_activity(
            "draft_solution",
            request,
            result_type=SolutionOutcome,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RETRY,
        )
        return outcome


# Above CHAT_TURN_SECONDS (at most 120), which the activity keeps to by itself.
CHAT_ACTIVITY_TIMEOUT = timedelta(seconds=150)


@workflow.defn(name="ChatTurnWorkflow")
class ChatTurnWorkflow:
    """One turn of talking an incident's solution through, `chat:<incident>:<seq>` (story 27a),
    on the product's solutions queue. Started by the API when a person sends a message."""

    @workflow.run
    async def run(self, request: ChatTurnRequest) -> ChatTurnOutcome:
        outcome: ChatTurnOutcome = await workflow.execute_activity(
            "chat_turn",
            request,
            result_type=ChatTurnOutcome,
            start_to_close_timeout=CHAT_ACTIVITY_TIMEOUT,
            retry_policy=RETRY,
        )
        return outcome
