"""Ask Aegis conversations (story C-09, plan C9): a person's questions about one environment and
the Assistant agent's answers, with the read-only tools it used. Each conversation is its
owner's alone. Text is redacted before it is stored.

A map_setup conversation (story C-11) helps an Admin set up the environment's System Map; its
answers may carry proposed changes to the map's draft, applied only by the Admin."""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

OPERATE = "operate"
MAP_SETUP = "map_setup"


class AskConversation(Base):
    __tablename__ = "ask_conversations"
    __table_args__ = (
        Index("ix_ask_conversations_owner", "owner", "updated_at"),
        CheckConstraint("mode IN ('operate', 'map_setup')", name="ck_ask_conversations_mode"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    product: Mapped[str] = mapped_column(String(32), nullable=False)
    environment: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default=OPERATE)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AskMessage(Base):
    __tablename__ = "ask_messages"
    __table_args__ = (Index("uq_ask_messages_seq", "conversation_id", "seq", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("ask_conversations.id", ondelete="CASCADE"), nullable=False
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)  # person or agent
    text: Mapped[str] = mapped_column(Text, nullable=False)
    # The tools the agent used for this answer: [{tool, arguments, summary}].
    tools: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    # Proposed draft changes (map_setup only): [{label, changes[], summary[], applied?}].
    proposals: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
