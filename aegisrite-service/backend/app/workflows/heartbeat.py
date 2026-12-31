"""AgentHeartbeatWorkflow: started by the `agent-heartbeat` schedule (TRD P5: no cron, no
in-process timers). It records that the worker running the agents is alive (BR-AGT-01): the
planning agent, the Diagnose agent (story 22), the Detect agent (story 12), and the Assistant
and Audit agents (19 Oct; the hourly check moved from Oversight to Audit in B1b), the Verify
agent (Aegis v2 B6) and the Oversight agent (B7)."""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy

HEARTBEAT_SCHEDULE_ID = "agent-heartbeat"
# Agents whose activities this worker runs.
HEARTBEAT_AGENTS = ("planning", "diagnose", "detect", "verify", "assistant", "audit", "oversight")


@workflow.defn(name="AgentHeartbeatWorkflow")
class AgentHeartbeatWorkflow:
    @workflow.run
    async def run(self) -> None:
        for agent in HEARTBEAT_AGENTS:
            await workflow.execute_activity(
                "record_heartbeat",
                agent,
                start_to_close_timeout=timedelta(seconds=10),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
