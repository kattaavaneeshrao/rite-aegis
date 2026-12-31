"""The hourly audit-chain check: started by its schedule on `aegis.system` every hour (TRD P5: no
cron in processes). The Audit agent verifies the ledger's hash chain (app.oversight).

The check was the Oversight agent's until B1b. The workflow type name `OversightWorkflow` and the
schedule id `oversight-audit-chain` stay, so schedules already in Temporal keep working."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

# Stable: the id of the schedule already created in every Temporal namespace.
AUDIT_CHAIN_SCHEDULE_ID = "oversight-audit-chain"
# The agent's card says hourly: a fixed part of what it is, not a setting.
EVERY = timedelta(hours=1)
RUN_TIMEOUT = timedelta(minutes=10)


@workflow.defn(name="OversightWorkflow")
class AuditChainWorkflow:
    @workflow.run
    async def run(self) -> bool:
        intact: bool = await workflow.execute_activity(
            "verify_audit_chain",
            result_type=bool,
            start_to_close_timeout=RUN_TIMEOUT,
            # It only reads the ledger, and its findings and incidents are idempotent.
            retry_policy=RetryPolicy(maximum_attempts=3),
        )
        return intact
