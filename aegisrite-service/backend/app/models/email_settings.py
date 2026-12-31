"""The installation's email notification settings (app.services.email_settings): one row, set by an
Admin in Settings, Notifications. No row: the SMTP_* values of .env apply. The password is sealed
with the integrations key like a System Map secret and never read back by the API."""

from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class EmailSettings(Base):
    __tablename__ = "notification_email_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_notification_email_settings_single"),
        CheckConstraint(
            "security IN ('STARTTLS', 'TLS', 'None')",
            name="ck_notification_email_settings_security",
        ),
        CheckConstraint("port BETWEEN 1 AND 65535", name="ck_notification_email_settings_port"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    security: Mapped[str] = mapped_column(String(8), nullable=False)
    username: Mapped[str] = mapped_column(String(254), nullable=False)
    # Fernet token (app.integrations.secrets); null: none saved, so SMTP_PASSWORD applies.
    password_sealed: Mapped[str | None] = mapped_column(Text, nullable=True)
    password_hint: Mapped[str] = mapped_column(String(8), nullable=False)
    sender: Mapped[str] = mapped_column(String(254), nullable=False)
    # The addresses told about every event the box sends, and the kinds of event it sends.
    recipients: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    events: Mapped[list[Any]] = mapped_column(JSONB, nullable=False)
    include_involved: Mapped[bool] = mapped_column(Boolean, nullable=False)
    min_priority: Mapped[str] = mapped_column(String(8), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
