import uuid
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin

TIERS = ("auto", "approve", "human", "investigate")
PRIORITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")


class Rule(Base, TimestampMixin):
    """A fault rule from a product's pack (BR-GOV-07). Loaded from packs, never edited in code."""

    __tablename__ = "rules"
    __table_args__ = (
        UniqueConstraint("product_id", "code", name="uq_rules_product_code"),
        CheckConstraint(
            "default_tier IN ('auto', 'approve', 'human', 'investigate')",
            name="ck_rules_default_tier",
        ),
        CheckConstraint(
            "default_priority IN ('CRITICAL', 'HIGH', 'MEDIUM', 'LOW')",
            name="ck_rules_default_priority",
        ),
        CheckConstraint("grouping_window_seconds > 0", name="ck_rules_grouping_window"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id", ondelete="RESTRICT"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    component: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[str] = mapped_column(Text, nullable=False)
    default_tier: Mapped[str] = mapped_column(String(16), nullable=False)
    default_priority: Mapped[str] = mapped_column(String(16), nullable=False)
    # Repeats on the same entity within this window join the open incident (BR-DET-03); an
    # open Shadow incident closes once the rule has been quiet this long (decision D4).
    grouping_window_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    action_code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # How to fill the action's parameters from the incident, e.g. {"table": "{entity}"}.
    action_parameters: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    # Phase 3 (story 19, G22): the fault's ordered fix, [{code, parameters}], under one approval.
    action_plan: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # How the pre-filter recognises the fault in log lines, from the fault catalog (G5). None
    # for the platform's U01 and U02, which the rule-free checks raise.
    # none_as_null: no block is SQL NULL, not JSON null, so "has a detection block" is IS NOT NULL.
    detection: Mapped[dict[str, Any] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    pack_version: Mapped[str] = mapped_column(String(32), nullable=False)


class Action(Base, TimestampMixin):
    """An allow-listed remediation a product exposes to Aegis (BR-APP-11, BR-GOV-10)."""

    __tablename__ = "actions"
    __table_args__ = (UniqueConstraint("product_id", "code", name="uq_actions_product_code"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    product_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("products.id", ondelete="RESTRICT"), nullable=False
    )
    code: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    # The call in words, shown on the approval (story 19): {param} or {param|when not given}.
    preview: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    endpoint_path: Mapped[str] = mapped_column(String(255), nullable=False)
    parameters_schema: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    precondition: Mapped[str] = mapped_column(Text, nullable=False)
    verification: Mapped[str] = mapped_column(Text, nullable=False)
    rollback: Mapped[str] = mapped_column(Text, nullable=False)
    affected_systems: Mapped[list[str]] = mapped_column(ARRAY(String(128)), nullable=False)
    # The kinds of box on the System Map it changes (story M-09).
    affects: Mapped[list[str]] = mapped_column(ARRAY(String(16)), nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)
    pack_version: Mapped[str] = mapped_column(String(32), nullable=False)
