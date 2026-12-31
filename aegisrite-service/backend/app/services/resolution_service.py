"""People categorise the resolution records of incidents where nothing ran (decision D5)."""

import uuid
from datetime import UTC, datetime

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import HTTP_422, AppError
from app.core.metrics import RESOLUTIONS_CATEGORISED
from app.models.fix_history import FixHistory
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.incident import CategoriseIn


class ResolutionService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def categorise(
        self, incident_id: uuid.UUID, request: CategoriseIn, actor: AuditActor
    ) -> FixHistory:
        timeline = IncidentTimeline(self.session)
        incident = await timeline.lock(incident_id)
        if incident is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="INCIDENT_NOT_FOUND",
                message=f"Incident {incident_id} was not found",
            )
        record = (
            await self.session.execute(
                select(FixHistory).where(FixHistory.incident_id == incident_id).with_for_update()
            )
        ).scalar_one_or_none()
        if record is None:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="INCIDENT_OPEN",
                message="The incident is still open; it has no resolution record yet",
            )

        note = (request.note or "").strip() or None
        reason = (request.reason or "").strip() or None
        if request.category == "fixed_manually" and note is None:
            raise AppError(
                status_code=HTTP_422,
                code="NOTE_REQUIRED",
                message="Say what was done to fix it",
            )
        previous = record.category
        if previous is not None and reason is None:
            raise AppError(
                status_code=HTTP_422,
                code="REASON_REQUIRED",
                message="Changing a category needs a reason",
            )

        now = datetime.now(UTC)
        record.category = request.category
        record.category_note = note
        record.categorised_by = actor.name
        record.categorised_at = now
        if record.review_status == "needs_review":
            record.review_status = "categorised"
        if not record.verified:
            record.resolution_type = "manual" if request.category == "fixed_manually" else "none"

        await timeline.append(
            incident_id,
            "RESOLUTION_CATEGORISED",
            actor=actor,
            data={
                "category": request.category,
                "previous_category": previous,
                "note": note,
                "reason": reason,
            },
            occurred_at=now,
        )
        await AuditRepository(self.session).append_block(
            "RESOLUTION_CATEGORISED",
            {
                "fix_history_id": str(record.id),
                "category": request.category,
                "previous_category": previous,
            },
            actor=actor,
            target_type="incident",
            target_id=str(incident_id),
            reason=reason or f"Categorised as {request.category}",
        )
        await self.session.commit()
        await self.session.refresh(record)

        RESOLUTIONS_CATEGORISED.labels(record.product, record.rule_code, request.category).inc()
        return record
