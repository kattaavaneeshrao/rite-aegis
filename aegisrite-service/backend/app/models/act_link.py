"""`ActLink`: the nonce behind one signed "act from Teams or email" link.

A card's Approve, Reject, Confirm resolved or Answer button opens a link that holds a short-lived
signed token (app.notifications.actlinks). The token's `jti` is a row here, written when the
token is made; the row is claimed (`used_at`) just before the action runs, so a link works once.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ActLink(Base):
    __tablename__ = "act_links"
    __table_args__ = (Index("ix_act_links_expires_at", "expires_at"),)

    # The token's `jti`.
    nonce: Mapped[str] = mapped_column(String(64), primary_key=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    # What the action is about: an approval's id, or an incident's id.
    subject: Mapped[str] = mapped_column(String(64), nullable=False)
    incident_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    # teams or email: where the link was shown.
    channel: Mapped[str] = mapped_column(String(8), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
