"""Hosts Aegis may reach over plain http, allowed by an Admin (app.services.http_hosts).

Everything else a component points at must be https. Aegis's own services in its stack are allowed
in .env (INTEGRATION_HTTP_ALLOWED_HOSTS) instead.
"""

from datetime import datetime

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class HttpAllowedHost(Base):
    __tablename__ = "http_allowed_hosts"

    # Lower case, without a scheme or port: "132.145.153.37", "loki.internal".
    host: Mapped[str] = mapped_column(String(253), primary_key=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    added_by: Mapped[str] = mapped_column(String(254), nullable=False)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
