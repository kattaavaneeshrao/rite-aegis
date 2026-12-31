import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.schemas.audit import AuditActor


class IncidentTimeline:
    """Writes an incident's timeline. Callers lock the incident first (`lock`), so entries
    are numbered without gaps or clashes."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock(self, incident_id: uuid.UUID) -> Incident | None:
        stmt = select(Incident).where(Incident.id == incident_id).with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def append(
        self,
        incident_id: uuid.UUID,
        event_type: str,
        *,
        actor: AuditActor,
        data: dict[str, Any],
        occurred_at: datetime | None = None,
        source_event_id: str | None = None,
    ) -> bool:
        """Add an entry. Returns False when `source_event_id` is already on a timeline."""
        next_seq = (
            await self.session.execute(
                select(func.coalesce(func.max(IncidentEvent.seq), 0) + 1).where(
                    IncidentEvent.incident_id == incident_id
                )
            )
        ).scalar_one()
        stmt = (
            insert(IncidentEvent)
            .values(
                id=uuid.uuid4(),
                incident_id=incident_id,
                seq=next_seq,
                type=event_type,
                occurred_at=occurred_at or datetime.now(UTC),
                actor=actor.name,
                actor_type=actor.type,
                source_event_id=source_event_id,
                data=data,
            )
            .on_conflict_do_nothing(index_elements=["source_event_id"])
            .returning(IncidentEvent.id)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none() is not None

    async def list_for(self, incident_id: uuid.UUID) -> list[IncidentEvent]:
        stmt = (
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == incident_id)
            .order_by(IncidentEvent.seq)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def find_by_source_event_id(self, source_event_id: str) -> IncidentEvent | None:
        stmt = select(IncidentEvent).where(IncidentEvent.source_event_id == source_event_id)
        return (await self.session.execute(stmt)).scalar_one_or_none()
