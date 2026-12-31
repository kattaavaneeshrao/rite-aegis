"""Signals to incident workflows: a user's close request, a Suspected incident confirmed or
dismissed, a solution's plan asked for, and releases of the kill switch or an agent pause."""

import logging
from typing import Any

from fastapi import status
from temporalio.service import RPCError, RPCStatusCode

from app.core.core_client import get_core_client
from app.core.errors import AppError
from app.models.incident import TERMINAL_STATES, Incident
from app.schemas.audit import AuditActor
from app.workflows import lifecycle
from app.workflows.types import CloseRequest, ConfirmRequest, PlanRequest, ProposalRequest

logger = logging.getLogger(__name__)


async def request_close(incident: Incident, actor: AuditActor, reason: str) -> None:
    """Ask the incident's workflow to close it (decision D4). The workflow records the close.

    While an incident is open its workflow id names only its own run (or the runs it
    continued as), because the next incident on that key can start only after it closes.
    """
    if incident.status in TERMINAL_STATES:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_CLOSED",
            message=f"Incident {incident.incident_key} is already closed",
        )
    if incident.status == "EXECUTING":
        # The product has been called; the action can't be recalled, so let it finish.
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ACTION_IN_PROGRESS",
            message=(
                f"An action is running on {incident.incident_key}; close it once the action "
                "has finished"
            ),
        )
    try:
        client = await get_core_client()
        await client.get_workflow_handle(incident.workflow_id).signal(
            "close_requested", CloseRequest(actor=actor.name, actor_type=actor.type, reason=reason)
        )
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NO_WORKFLOW",
                message=f"Incident {incident.incident_key} has no running workflow to close it",
            ) from exc
        raise _core_unavailable() from exc
    except Exception as exc:
        raise _core_unavailable() from exc


async def _signal_suspected(incident: Incident, signal: str, payload: Any, verb: str) -> None:
    if incident.status != "SUSPECTED":
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="NOT_SUSPECTED",
            message=f"Incident {incident.incident_key} is not Suspected, so it can't be {verb}",
        )
    try:
        client = await get_core_client()
        await client.get_workflow_handle(incident.workflow_id).signal(signal, payload)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NO_WORKFLOW",
                message=f"Incident {incident.incident_key} has no running workflow",
            ) from exc
        raise _core_unavailable() from exc
    except Exception as exc:
        raise _core_unavailable() from exc


async def request_confirm(incident: Incident, actor: AuditActor, reason: str) -> None:
    """A person confirms a Suspected incident (story 11, G10). Its workflow makes it OPEN and
    asks for a proposal."""
    await _signal_suspected(
        incident,
        "confirm",
        ConfirmRequest(actor=actor.name, actor_type=actor.type, reason=reason),
        "confirmed",
    )


async def request_dismiss(incident: Incident, actor: AuditActor, reason: str) -> None:
    """A person dismisses a Suspected incident as a false positive (story 11, G10). Its
    workflow closes it with close_reason `dismissed`."""
    await _signal_suspected(
        incident,
        "dismiss",
        CloseRequest(actor=actor.name, actor_type=actor.type, reason=reason),
        "dismissed",
    )


# While these, the incident's action is in flight: a new proposal waits for it to end.
ACTION_IN_FLIGHT = ("AWAITING_APPROVAL", "EXECUTING", "VERIFYING")


async def request_solution_plan(
    incident: Incident, version: int, actor: AuditActor, reason: str
) -> None:
    """A person asks for a solution's recommended plan to be proposed. The planning agent
    decides it at tier `approve`, and that person can't approve it (G30). The caller has
    checked the solution; this checks the incident."""
    _check_can_propose(incident)
    try:
        client = await get_core_client()
        await client.get_workflow_handle(incident.workflow_id).signal(
            "propose_solution_plan",
            PlanRequest(actor=actor.name, actor_type=actor.type, version=version, reason=reason),
        )
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NO_WORKFLOW",
                message=f"Incident {incident.incident_key} has no running workflow",
            ) from exc
        raise _core_unavailable() from exc
    except Exception as exc:
        raise _core_unavailable() from exc


async def _signal(incident: Incident, name: str, payload: Any) -> None:
    try:
        client = await get_core_client()
        await client.get_workflow_handle(incident.workflow_id).signal(name, payload)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NO_WORKFLOW",
                message=f"Incident {incident.incident_key} has no running workflow",
            ) from exc
        raise _core_unavailable() from exc
    except Exception as exc:
        raise _core_unavailable() from exc


async def request_do_it_myself(incident: Incident, actor: AuditActor, reason: str) -> None:
    """A person takes the incident on to do by hand (story 29, G31). A pending approval is
    cancelled, so nothing runs meanwhile."""
    if incident.status in TERMINAL_STATES:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_CLOSED",
            message=f"Incident {incident.incident_key} is already closed",
        )
    if incident.status == "SUSPECTED":
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="SUSPECTED",
            message=f"Confirm {incident.incident_key} first: it is still Suspected",
        )
    if incident.status == "EXECUTING":
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ACTION_IN_PROGRESS",
            message=f"An action is running on {incident.incident_key}; let it finish first",
        )
    await _signal(
        incident,
        "do_it_myself",
        CloseRequest(actor=actor.name, actor_type=actor.type, reason=reason),
    )


async def request_manual_done(incident: Incident, actor: AuditActor, note: str) -> None:
    """They did it by hand (G31): the incident closes as `manual_fix` with their note."""
    if incident.status in TERMINAL_STATES:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_CLOSED",
            message=f"Incident {incident.incident_key} is already closed",
        )
    if incident.outcome != "in_hand":
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="NOT_IN_HAND",
            message=f"Choose Do it myself on {incident.incident_key} first",
        )
    await _signal(
        incident,
        "manual_done",
        CloseRequest(actor=actor.name, actor_type=actor.type, reason=note),
    )


async def request_new_proposal(incident: Incident, actor: AuditActor, reason: str) -> None:
    """A person asks for another proposal, as after a rejection (G28). They become its
    requester and can't approve it (G30)."""
    _check_can_propose(incident)
    try:
        client = await get_core_client()
        await client.get_workflow_handle(incident.workflow_id).signal(
            "repropose", ProposalRequest(actor=actor.name, actor_type=actor.type, reason=reason)
        )
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NO_WORKFLOW",
                message=f"Incident {incident.incident_key} has no running workflow",
            ) from exc
        raise _core_unavailable() from exc
    except Exception as exc:
        raise _core_unavailable() from exc


def _check_can_propose(incident: Incident) -> None:
    if incident.status in TERMINAL_STATES:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ALREADY_CLOSED",
            message=f"Incident {incident.incident_key} is already closed",
        )
    if incident.status == "SUSPECTED":
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="SUSPECTED",
            message=f"Confirm {incident.incident_key} first: it is still Suspected",
        )
    if incident.status in ACTION_IN_FLIGHT:
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="ACTION_IN_PROGRESS",
            message=(
                f"{incident.incident_key} already has an action awaiting approval or running; "
                "decide or finish it first"
            ),
        )


async def release_held_incidents(
    incidents: list[Incident], signal: str = lifecycle.WAIT_KILLSWITCH
) -> int:
    """Tell each held incident, in the order given, that what held it has been released; each
    re-evaluates (BR-GOV-04). Incidents held for another reason ignore the signal. Returns how
    many were signalled; an incident whose workflow has gone is skipped."""
    if not incidents:
        return 0
    try:
        client = await get_core_client()
    except Exception:
        # The release itself stands; held incidents also re-check on their own every 15 minutes.
        logger.exception("Core unreachable: %d held incident(s) not signalled", len(incidents))
        return 0
    signalled = 0
    for incident in incidents:
        try:
            await client.get_workflow_handle(incident.workflow_id).signal(signal)
            signalled += 1
        except RPCError as exc:
            logger.warning("Could not signal incident %s: %s", incident.incident_key, exc)
    return signalled


def _core_unavailable() -> AppError:
    return AppError(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        code="CORE_UNAVAILABLE",
        message="The incident workflow could not be reached; try again shortly",
    )
