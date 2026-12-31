"""SecuritySweepWorkflow (story S-01): started by its schedule on `aegis.system` every
SECURITY_SWEEP_MINUTES (TRD P5: no cron in processes)."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

with workflow.unsafe.imports_passed_through():
    from app.security.sweep import SweepRequest

SECURITY_SCHEDULE_ID = "security-sweep"
RUN_TIMEOUT = timedelta(minutes=10)


@workflow.defn(name="SecuritySweepWorkflow")
class SecuritySweepWorkflow:
    @workflow.run
    async def run(self, request: SweepRequest) -> int:
        opened: int = await workflow.execute_activity(
            "security_sweep",
            request,
            result_type=int,
            start_to_close_timeout=RUN_TIMEOUT,
            # The log checks continue from where they stopped, so a second attempt is safe.
            retry_policy=RetryPolicy(maximum_attempts=2),
        )
        return opened
