"""The code repository an application's code fixes go to, and what each of its environments does
with it (app.services.code_repository). No row: the server's SDLC_REPOSITORIES value for the
application applies."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ProductCodeRepository(Base):
    """The repository, shared by every environment of the application."""

    __tablename__ = "product_repositories"
    __table_args__ = (
        CheckConstraint(
            "provider IN ('github', 'gitlab', 'bitbucket', 'azure')",
            name="ck_product_repositories_provider",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("products.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False)
    owner: Mapped[str] = mapped_column(String(200), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    # A self-managed GitLab's address; None for every other host.
    host_url: Mapped[str | None] = mapped_column(String(255))
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class EnvironmentCodeRepository(Base):
    """One environment's use of the application's repository: its branch, where the deployed app
    answers (for the SDLC service's QA and deploy checks) and whether it is registered there."""

    __tablename__ = "environment_repositories"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    environment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("environments.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    base_branch: Mapped[str] = mapped_column(String(255), nullable=False)
    app_url: Mapped[str | None] = mapped_column(String(500))
    version_url: Mapped[str | None] = mapped_column(String(500))
    allow_writes: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    # When the SDLC service accepted the registration; None while it has not (and why, below).
    sdlc_registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sdlc_message: Mapped[str | None] = mapped_column(String(500))
    updated_by: Mapped[str] = mapped_column(String(254), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
