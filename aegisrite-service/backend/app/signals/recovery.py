"""A component that answers its probe again closes its own incident (story M-07).

The probe loop notices the recovery (app.signals.probes.save_probes); this finds the open
"<name> is down" incident of that component and asks its workflow to close it, the normal close
path: timeline entry, audit block and resolution record, recovered on its own. An incident a
person already closed isn't there to find, so nothing happens; a later outage is a new incident.
"""

import logging
from collections.abc import Awaitable, Callable, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.service import RPCError, RPCStatusCode

from app.core.core_client import get_core_client
from app.integrations.boxes import probe_component
from app.models.incident import TERMINAL_STATES, Incident
from app.services.platform_rules import UNCLASSIFIED
from app.signals.probes import Recovery
from app.workflows.lifecycle import is_component_down
from app.workflows.types import CloseRequest

logger = logging.getLogger(__name__)

ACTOR = "aegis-probes"

CloseSignal = Callable[[Incident, CloseRequest], Awaitable[None]]


def duration_text(seconds: int) -> str:
    """4m 12s, 1h 03m, 2d 4h: how long a component was down."""
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {rest:02d}s"
    hours, minutes = divmod(minutes, 60)
    if hours < 48:
        return f"{hours}h {minutes:02d}m"
    return f"{hours // 24}d {hours % 24}h"


def recovery_text(name: str, down_seconds: int) -> str:
    return f"{name} answers again (down for {duration_text(down_seconds)})"


async def _signal_close(incident: Incident, request: CloseRequest) -> None:
    client = await get_core_client()
    await client.get_workflow_handle(incident.workflow_id).signal("close_requested", request)


async def open_incidents_of(session: AsyncSession, recovery: Recovery) -> list[Incident]:
    """The open "is down" incidents of the component that answers again."""
    target = recovery.target
    rows = await session.execute(
        select(Incident).where(
            Incident.product == target.product,
            Incident.environment == target.environment,
            Incident.rule_id == UNCLASSIFIED,
            Incident.status.not_in(TERMINAL_STATES),
        )
    )
    component = probe_component(target.component_id)
    found: list[Incident] = []
    for incident in rows.scalars():
        if not is_component_down(incident.diagnostic_pack):
            continue
        probe = incident.diagnostic_pack["probe"]
        if probe.get("component") == component:
            found.append(incident)
    return found


async def close_recovered(
    session_factory: async_sessionmaker[AsyncSession],
    recoveries: Iterable[Recovery],
    signal: CloseSignal = _signal_close,
) -> list[Recovery]:
    """Ask each recovered component's open incident to close. Returns the recoveries to try
    again (the workflow couldn't be reached); an incident with no workflow is left to its quiet
    window."""
    retry: list[Recovery] = []
    for recovery in recoveries:
        try:
            async with session_factory() as session:
                incidents = await open_incidents_of(session, recovery)
            request = CloseRequest(
                actor=ACTOR,
                actor_type="system",
                reason=recovery_text(recovery.target.name, recovery.down_seconds),
                recovered=True,
                down_seconds=recovery.down_seconds,
            )
            for incident in incidents:
                try:
                    await signal(incident, request)
                except RPCError as exc:
                    if exc.status != RPCStatusCode.NOT_FOUND:
                        raise
                    logger.warning("Incident %s has no running workflow to close", incident.id)
        except Exception:
            logger.exception(
                "Closing the incident of %s failed; trying again", recovery.target.name
            )
            retry.append(recovery)
    return retry
