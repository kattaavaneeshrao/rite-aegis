"""AuditReviewWorkflow: started by the `audit-review` schedule (AUDIT_REVIEW_CRON, India time; by
default Monday 06:00) on `aegis.system`, and when an Admin asks (`POST /audit/reports:run`). The
Audit agent samples the incidents closed since its last report and writes one model-backed review
(app.oversight.audit_review). The hourly hash-chain check is `OversightWorkflow`
(workflows.oversight)."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.oversight.types import AuditReviewRequest

AUDIT_REVIEW_SCHEDULE_ID = "audit-review"
# The id an on-demand run takes: one at a time (a second asked for while it runs is refused).
AUDIT_REVIEW_RUN_ID = "audit-review-run"
RUN_TIMEOUT = timedelta(minutes=15)


@workflow.defn(name="AuditReviewWorkflow")
class AuditReviewWorkflow:
    @workflow.run
    async def run(self, request: AuditReviewRequest) -> str:
        report_id: str = await workflow.execute_activity(
            "run_audit_review",
            request,
            result_type=str,
            start_to_close_timeout=RUN_TIMEOUT,
            # Not tried again: a second attempt after the report was written would write another.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return report_id
