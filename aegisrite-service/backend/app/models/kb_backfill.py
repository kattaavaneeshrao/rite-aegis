"""The marker a knowledge-base backfill leaves for each incident it wrote
(app.services.kb_backfill), so running it again skips that incident."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, String, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class KbBackfillMarker(Base):
    __tablename__ = "kb_backfill_markers"

    incident_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    fix_id: Mapped[str] = mapped_column(String(128), nullable=False)
    written_by: Mapped[str] = mapped_column(String(128), nullable=False)
    written_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
