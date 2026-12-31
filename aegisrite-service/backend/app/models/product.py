import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin


class SoftDeleteMixin:
    """Set when an Admin deleted the row while incidents still referred to it: the row stays as
    history and every query hides it (app/models/soft_delete.py). Migration 0072."""

    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    delete_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Product(Base, TimestampMixin, SoftDeleteMixin):
    """A Rite product monitored by Aegis, such as RiteSync."""

    __tablename__ = "products"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    key: Mapped[str] = mapped_column(String(32), unique=True, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)

    environments: Mapped[list["Environment"]] = relationship(
        back_populates="product",
        order_by="Environment.display_order",
        lazy="raise",
    )


class Environment(Base, TimestampMixin, SoftDeleteMixin):
    """One deployment of a product, such as RiteSync's STALLION_PROD."""

    __tablename__ = "environments"
    __table_args__ = (
        UniqueConstraint("product_id", "key", name="uq_environments_product_key"),
        CheckConstraint(
            "mode IN ('shadow', 'supervised', 'autonomous')",
            name="ck_environments_mode",
        ),
        CheckConstraint(
            "detection_mode IN ('off', 'shadow', 'live')",
            name="ck_environments_detection_mode",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("products.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    key: Mapped[str] = mapped_column(String(32), nullable=False)
    display_order: Mapped[int] = mapped_column(Integer, nullable=False)
    # How far Aegis may act here (BR-APP-13); an Admin's new environment starts Supervised.
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="supervised")
    # The Detect agent's mode here (app.services.detection_modes), set by an Admin.
    detection_mode: Mapped[str] = mapped_column(
        String(8), nullable=False, default="shadow", server_default="shadow"
    )

    product: Mapped[Product] = relationship(back_populates="environments", lazy="raise")
