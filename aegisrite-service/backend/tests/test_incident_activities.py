"""The incident workflow's activities against PostgreSQL: create, group, close."""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.exceptions import ApplicationError

from app.activities.incidents import IncidentActivities
from app.models.audit import AuditBlock
from app.models.fix_history import FixHistory
from app.services.audit_service import verify_chain_integrity
from app.workflows.types import CloseIncidentRequest, IncidentRef, RepeatRequest
from tests.fakes import run_activity
from tests.incident_helpers import (
    audit_count,
    detection,
    load_incident,
    raise_incident,
    timeline_types,
)


def close_request(incident_id: str, reason: str = "closed_by_user") -> CloseIncidentRequest:
    return CloseIncidentRequest(
        incident_id=incident_id,
        close_reason=reason,
        actor="operator@aegis.test",
        actor_type="user",
        reason="Lock released by the DBA",
    )


async def test_first_detection_raises_an_open_incident_from_the_rule(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    first = detection()
    ref: IncidentRef = await run_activity(
        IncidentActivities(session_factory).create_incident, first
    )
    assert ref.incident_id is not None
    assert ref.grouping_window_seconds == 900

    incident = await load_incident(session_factory, ref.incident_id)
    assert (incident.status, incident.outcome) == ("OPEN", "pending")
    # F01's priority is its catalog severity, medium (decision G5).
    assert (incident.priority, incident.tier) == ("MEDIUM", "auto")
    assert incident.grouping_key == "RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    # F01 is the catalog's "502 Bad Gateway on one table" (decision G5).
    assert incident.title == "502 Bad Gateway on one table on STG_O2C_ORDERS"
    assert incident.workflow_id == "incident:test"
    assert incident.source_event_id == first.event_id
    assert await timeline_types(session_factory, ref.incident_id) == ["DETECTED"]

    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "INCIDENT_DETECTED")
            )
        ).scalar_one()
    assert (block.actor, block.actor_type) == ("operator@aegis.test", "user")
    assert block.target_id == ref.incident_id


async def test_redelivered_first_event_raises_nothing(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    _, first = await raise_incident(session_factory)
    activities = IncidentActivities(session_factory)

    again = await run_activity(activities.create_incident, first, workflow_run_id="run-2")

    assert again.incident_id is None


async def test_retry_of_the_same_run_returns_the_same_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, first = await raise_incident(session_factory)

    retried = await run_activity(IncidentActivities(session_factory).create_incident, first)

    assert retried.incident_id == incident_id


async def test_unknown_rule_is_not_recordable(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    with pytest.raises(ApplicationError) as info:
        await run_activity(
            IncidentActivities(session_factory).create_incident, detection(rule="F99")
        )
    assert info.value.non_retryable


async def test_repeat_is_grouped_and_a_redelivered_repeat_is_ignored(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    activities = IncidentActivities(session_factory)
    repeat = RepeatRequest(incident_id=incident_id, detection=detection())

    added = await run_activity(activities.record_repeat, repeat)
    again = await run_activity(activities.record_repeat, repeat)

    assert (added, again) == (True, False)
    incident = await load_incident(session_factory, incident_id)
    assert incident.detection_count == 2
    assert await timeline_types(session_factory, incident_id) == ["DETECTED", "DETECTION_GROUPED"]


async def test_close_writes_a_flagged_resolution_record_once(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    activities = IncidentActivities(session_factory)

    await run_activity(activities.close_incident, close_request(incident_id))
    await run_activity(activities.close_incident, close_request(incident_id))

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.close_reason) == ("CLOSED", "closed_by_user")
    assert incident.closed_at is not None
    assert await timeline_types(session_factory, incident_id) == [
        "DETECTED",
        "CLOSED",
        "RESOLUTION_RECORDED",
    ]
    async with session_factory() as session:
        records = (
            await session.execute(
                select(FixHistory).where(FixHistory.incident_id == uuid.UUID(incident_id))
            )
        ).scalars().all()
        chain = list(
            (await session.execute(select(AuditBlock).order_by(AuditBlock.sequence_number)))
            .scalars()
        )
    [record] = records
    assert (record.review_status, record.resolution_type, record.verified) == (
        "needs_review",
        "none",
        False,
    )
    assert record.knowledge_eligible is False
    assert await audit_count(session_factory, "INCIDENT_CLOSED") == 1
    assert await audit_count(session_factory, "RESOLUTION_RECORDED") == 1
    assert verify_chain_integrity(chain).valid


async def test_a_closed_incident_takes_no_repeats(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    activities = IncidentActivities(session_factory)
    await run_activity(activities.close_incident, close_request(incident_id, "fault_cleared"))

    repeat = RepeatRequest(incident_id=incident_id, detection=detection())
    assert await run_activity(activities.record_repeat, repeat) is False
