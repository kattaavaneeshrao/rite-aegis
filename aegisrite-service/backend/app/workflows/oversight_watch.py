"""OversightWatchWorkflow: Oversight's watch after the SDLC Service reports a fix `resolved`
(SDLC v5).

"Once a ticket is solved we keep it open for 7 days; only when, after 7 days, Oversight gives a
green signal observing the deployed version do we close the ticket on Aegis."

Started by the `resolved` event (app.sdlc.watch), one per work item, on `aegis.system`. It sleeps,
and every `check_seconds` looks for the error coming back (app.sdlc.watch_activities). If it did,
the watch stops at once: the incident is reopened for a person to approve a new fix (or, when an
earlier watch of the incident was reopened already, flagged for a person), and the SDLC ledger is
told `reopened`. If the watch time passes without it, the incident is closed, the knowledge base
gets the entry, and the ledger is told `closed`.

The knowledge and ledger calls are retried by Temporal until they succeed (a ledger refusal that
cannot change is logged and the watch still ends). They never reopen the incident.

The timing is in the input, fixed when the watch began (SDLC_WATCH_SECONDS,
SDLC_WATCH_CHECK_SECONDS). This code does no I/O; every change goes through an activity.
"""

from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

with workflow.unsafe.imports_passed_through():
    from app.sdlc.types import WatchCheck, WatchEnd, WatchRef, WatchRequest

ACTIVITY_TIMEOUT = timedelta(minutes=2)
# Reads and records in the database: tried again, quickly then slowly, until they succeed.
RECORD_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=2), maximum_interval=timedelta(minutes=5)
)
# The knowledge base and the SDLC ledger can be down for a while.
REMOTE_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=10), maximum_interval=timedelta(minutes=15)
)


@workflow.defn(name="OversightWatchWorkflow")
class OversightWatchWorkflow:
    @workflow.run
    async def run(self, request: WatchRequest) -> str:
        ref = WatchRef(watch_id=request.watch_id)
        ends = workflow.now() + timedelta(seconds=request.watch_seconds)
        while True:
            remaining = (ends - workflow.now()).total_seconds()
            if remaining > 0:
                await workflow.sleep(min(float(request.check_seconds), remaining))
            check: WatchCheck = await workflow.execute_activity(
                "check_oversight_watch",
                ref,
                result_type=WatchCheck,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=RECORD_RETRY,
            )
            if check.recurred:
                return await self._recurred(ref)
            if workflow.now() >= ends:
                return await self._green(ref)

    async def _green(self, ref: WatchRef) -> str:
        await workflow.execute_activity(
            "close_watched_incident",
            ref,
            result_type=bool,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        await workflow.execute_activity(
            "write_watch_knowledge",
            ref,
            result_type=bool,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=REMOTE_RETRY,
        )
        await self._tell_ledger(WatchEnd(watch_id=ref.watch_id, status="closed"))
        return "closed"

    async def _recurred(self, ref: WatchRef) -> str:
        end: WatchEnd = await workflow.execute_activity(
            "end_watch_on_recurrence",
            ref,
            result_type=WatchEnd,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=RECORD_RETRY,
        )
        await self._tell_ledger(end)
        return end.status

    async def _tell_ledger(self, end: WatchEnd) -> None:
        try:
            await workflow.execute_activity(
                "post_watch_closure",
                end,
                result_type=bool,
                start_to_close_timeout=ACTIVITY_TIMEOUT,
                retry_policy=REMOTE_RETRY,
            )
        except ActivityError:
            # A refusal that retrying cannot change: it is on the watch row (`last_error`).
            workflow.logger.exception(
                "The SDLC ledger refused the closure of watch %s", end.watch_id
            )
