"""An Admin's override of a server setting for one application, or one of its environments
(app.services.app_settings). No row: the server's .env value applies."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AppSetting(Base):
    __tablename__ = "app_settings"
    __table_args__ = (
        CheckConstraint(
            "key IN ('silence_seconds', 'probe_failures_before_incident', "
            "'sdlc_watch_seconds', 'sdlc_watch_check_seconds')",
            name="ck_app_settings_key",
        ),
        CheckConstraint("value > 0", name="ck_app_settings_value"),
        Index(
            "uq_app_settings_product",
            "product_id",
            "key",
            unique=True,
            postgresql_where=text("environment_id IS NULL"),
        ),
        Index(
            "uq_app_settings_environment",
            "product_id",
            "environment_id",
            "key",
            unique=True,
            postgresql_where=text("environment_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    # None: every environment of the product.
    environment_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("environments.id", ondelete="CASCADE")
    )
    key: Mapped[str] = mapped_column(String(48), nullable=False)
    value: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
