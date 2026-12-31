"""Builders shared by the incident tests."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.models.audit import AuditBlock
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.workflows.types import Detection, IncidentRef
from tests.fakes import run_activity


def detection(**changes: Any) -> Detection:
    fields: dict[str, Any] = {
        "event_id": f"evt-{uuid.uuid4().hex[:8]}",
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "rule": "F01",
        "entity": "STG_O2C_ORDERS",
        "summary": "RiteSync extraction delay on stage table STG_O2C_ORDERS",
        "diagnostic_pack": {"target_table": "STG_O2C_ORDERS"},
        "occurred_at": datetime.now(UTC).isoformat(),
        "actor": "operator@aegis.test",
        "actor_type": "user",
    }
    return Detection(**(fields | changes))


async def raise_incident(
    session_factory: async_sessionmaker[AsyncSession], **changes: Any
) -> tuple[str, Detection]:
    """Create an incident as the workflow's first activity does. Returns its id."""
    first = detection(**changes)
    ref: IncidentRef = await run_activity(
        IncidentActivities(session_factory).create_incident, first
    )
    assert ref.incident_id is not None
    return ref.incident_id, first


async def load_incident(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str
) -> Incident:
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        return incident


async def timeline_types(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str
) -> list[str]:
    async with session_factory() as session:
        rows = await session.execute(
            select(IncidentEvent.type)
            .where(IncidentEvent.incident_id == uuid.UUID(incident_id))
            .order_by(IncidentEvent.seq)
        )
        return list(rows.scalars())


async def audit_count(session_factory: async_sessionmaker[AsyncSession], event_type: str) -> int:
    async with session_factory() as session:
        stmt = (
            select(func.count()).select_from(AuditBlock).where(AuditBlock.event_type == event_type)
        )
        return (await session.execute(stmt)).scalar_one()


async def execute_sql(
    session_factory: async_sessionmaker[AsyncSession], statement: str, **params: Any
) -> None:
    async with session_factory() as session:
        await session.execute(text(statement).bindparams(**params))
        await session.commit()


async def set_detection_mode(
    session_factory: async_sessionmaker[AsyncSession], mode: str, environment: str = "LOCAL_STACK"
) -> None:
    """Set an environment's Detect agent mode directly (the conftest resets it to shadow)."""
    await execute_sql(
        session_factory,
        "UPDATE environments SET detection_mode = :mode WHERE key = :environment",
        mode=mode,
        environment=environment,
    )


async def set_mode(
    session_factory: async_sessionmaker[AsyncSession], environment: str, mode: str
) -> None:
    """Set an environment's mode directly (the conftest puts every one back in Shadow)."""
    await execute_sql(
        session_factory,
        "UPDATE environments SET mode = :mode WHERE key = :environment",
        mode=mode,
        environment=environment,
    )
