"""OversightReviewWorkflow: started every minute by the `oversight-review` schedule on
`aegis.system` (TRD P5: no cron in processes). The Oversight agent reads the decisions made since
its last look and reviews each with a model (app.oversight.review), beside the incidents and never
in their path."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.oversight.types import ReviewTick

OVERSIGHT_REVIEW_SCHEDULE_ID = "oversight-review"
REVIEW_EVERY = timedelta(seconds=60)
# A pass reviews at most a handful of decisions within PASS_SECONDS (app.oversight.review).
RUN_TIMEOUT = timedelta(minutes=8)


@workflow.defn(name="OversightReviewWorkflow")
class OversightReviewWorkflow:
    @workflow.run
    async def run(self) -> ReviewTick:
        tick: ReviewTick = await workflow.execute_activity(
            "review_oversight_queue",
            result_type=ReviewTick,
            start_to_close_timeout=RUN_TIMEOUT,
            # Not retried: the next minute's pass picks up whatever this one left in the queue,
            # and a retry could review the same decisions twice at the cap's expense.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return tick
