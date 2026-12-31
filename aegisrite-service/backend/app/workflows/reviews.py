"""DismissalReviewWorkflow: started every Monday by the `dismissal-review` schedule (story 15;
TRD P5: no cron in processes). It samples the week before's dismissals into the review queue."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.detection.reviews import SampleRequest

REVIEW_SCHEDULE_ID = "dismissal-review"


@workflow.defn(name="DismissalReviewWorkflow")
class DismissalReviewWorkflow:
    @workflow.run
    async def run(self, request: SampleRequest) -> int:
        sampled: int = await workflow.execute_activity(
            "sample_dismissals",
            request,
            result_type=int,
            start_to_close_timeout=timedelta(minutes=2),
            retry_policy=RetryPolicy(maximum_attempts=5),
        )
        return sampled
