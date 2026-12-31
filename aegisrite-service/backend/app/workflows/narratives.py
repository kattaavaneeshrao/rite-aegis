"""CommentaryWorkflow and ShiftReportWorkflow (stories C-07, C-08): started by their schedules
on `aegis.system` (TRD P5: no cron in processes), and a report also when someone asks."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.narratives.types import CommentaryRequest, ReportRequest

COMMENTARY_SCHEDULE_ID = "health-commentary"
REPORT_SCHEDULE_ID = "shift-report"
# Each environment's model call is bounded by SOLUTION_BUDGET_SECONDS; a run covers a handful.
RUN_TIMEOUT = timedelta(minutes=15)


@workflow.defn(name="CommentaryWorkflow")
class CommentaryWorkflow:
    @workflow.run
    async def run(self, request: CommentaryRequest) -> int:
        written: int = await workflow.execute_activity(
            "write_commentary",
            request,
            result_type=int,
            start_to_close_timeout=RUN_TIMEOUT,
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
        return written


@workflow.defn(name="ShiftReportWorkflow")
class ShiftReportWorkflow:
    @workflow.run
    async def run(self, request: ReportRequest) -> list[str]:
        ids: list[str] = await workflow.execute_activity(
            "write_shift_report",
            request,
            result_type=list[str],
            start_to_close_timeout=RUN_TIMEOUT,
            # Not tried again: a second attempt would write the reports twice.
            retry_policy=RetryPolicy(maximum_attempts=1),
        )
        return ids
