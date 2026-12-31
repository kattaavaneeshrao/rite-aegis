"""Oversight's watch after a resolved fix (SDLC v5).

"Once a ticket is solved we keep it open for 7 days; only when, after 7 days, Oversight gives a
green signal observing the deployed version do we close the ticket on Aegis."

The SDLC Service's `resolved` event only records the fix (app.sdlc.apply). `begin` then opens a
watch in the same transaction: a `sdlc_watches` row (what the API shows) and a timeline entry. After
the commit `start_watch` starts `OversightWatchWorkflow` (app.workflows.oversight_watch), a durable
Temporal workflow that sleeps, looks for the error coming back every SDLC_WATCH_CHECK_SECONDS, and
ends the watch after SDLC_WATCH_SECONDS: closed (nothing came back), or reopened (it did).

The timing is read when the event arrives and kept on the row and in the workflow's input.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError

from app.core.core_client import SYSTEM_TASK_QUEUE, get_core_client
from app.models.incident import Incident
from app.models.sdlc import (
    WATCH_FLAGGED,
    WATCH_REOPENED,
    WATCHING,
    SdlcWatch,
    SdlcWorkItem,
)
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.sdlc.types import WatchRequest
from app.services.app_settings import effective

logger = logging.getLogger(__name__)

WATCH_WORKFLOW = "OversightWatchWorkflow"
OVERSIGHT_ACTOR = AuditActor.system("oversight")
# The `by` the SDLC ledger is told.
LEDGER_ACTOR = "aegis-oversight"

# Starts the watch workflow for a request. Raises when Core cannot be reached (the event is then
# delivered again).
Starter = Callable[[WatchRequest], Awaitable[None]]


def workflow_id_for(watch_id: uuid.UUID | str) -> str:
    return f"oversight-watch-{watch_id}"


def _when(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def request_of(row: SdlcWatch) -> WatchRequest:
    """The workflow's input for a watch row (also for a start that must be repeated)."""
    return WatchRequest(
        watch_id=str(row.id),
        watch_seconds=max(int((row.watch_until - row.started_at).total_seconds()), 1),
        check_seconds=row.check_every_seconds,
    )


async def begin(
    session: AsyncSession,
    incident: Incident,
    item: SdlcWorkItem,
    recorded: dict[str, Any],
    now: datetime,
) -> SdlcWatch:
    """Open the watch for a fix that was just recorded as resolved. The incident is locked."""
    earlier = await session.scalar(
        select(func.count())
        .select_from(SdlcWatch)
        .where(
            SdlcWatch.incident_id == incident.id,
            SdlcWatch.status.in_((WATCH_REOPENED, WATCH_FLAGGED)),
        )
    )
    # The application's own length and interval, when an Admin set them; else the server's.
    values = await effective(session, incident.product_id, incident.environment_id)
    watch_seconds = values["sdlc_watch_seconds"]
    check = min(values["sdlc_watch_check_seconds"], watch_seconds)
    watch_id = uuid.uuid4()
    row = SdlcWatch(
        id=watch_id,
        incident_id=incident.id,
        sdlc_work_item_id=item.id,
        workflow_id=workflow_id_for(watch_id),
        status=WATCHING,
        error_signature=recorded.get("error_signature"),
        merge_sha=recorded.get("merge_sha"),
        pr_url=recorded.get("pr_url"),
        deployed_at=_when(recorded.get("deployed_at")),
        evidence=recorded.get("evidence"),
        started_at=now,
        watch_until=now + timedelta(seconds=watch_seconds),
        check_every_seconds=check,
        checks_done=0,
        earlier_reopens=int(earlier or 0),
    )
    session.add(row)
    await session.flush()
    await IncidentTimeline(session).append(
        incident.id,
        "OVERSIGHT_WATCH_STARTED",
        actor=OVERSIGHT_ACTOR,
        data={
            "work_item_id": item.work_item_id,
            "watch_until": row.watch_until.isoformat(),
            "check_every_seconds": check,
            "error_signature": row.error_signature,
            "merge_sha": row.merge_sha,
            "pr_url": row.pr_url,
        },
        occurred_at=now,
    )
    return row


async def start_watch(request: WatchRequest) -> None:
    """Start the watch workflow (a second start for the same watch changes nothing)."""
    client = await get_core_client()
    workflow_id = workflow_id_for(request.watch_id)
    try:
        await client.start_workflow(
            WATCH_WORKFLOW,
            request,
            id=workflow_id,
            task_queue=SYSTEM_TASK_QUEUE,
            id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
        )
    except WorkflowAlreadyStartedError:
        logger.info("Oversight watch %s is already running", workflow_id)
