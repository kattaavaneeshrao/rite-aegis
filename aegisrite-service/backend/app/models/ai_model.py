"""The AI models Aegis's agents call, set up by an Admin in the console (story M-05).

An Admin adds a model (its kind, address, model name, API key, limits), Aegis tests it before
saving, and each agent in the registry is linked to one of them from a dropdown
(`agents.ai_model_id`). Nothing about models is read from .env. The API key is encrypted with
the integrations key (app.integrations.secrets) and never returned, only its last characters.
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import expression

from app.models.base import Base


class AIModel(Base):
    __tablename__ = "ai_models"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    # A kind from app.ai.models.KIND_LIST: an open-source model server (vLLM, Ollama, Hugging
    # Face TGI, LM Studio / llama.cpp), OpenAI, Anthropic, Groq, OpenAI-compatible or Azure OpenAI.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    base_url: Mapped[str] = mapped_column(String(500), nullable=False)
    model: Mapped[str] = mapped_column(String(120), nullable=False)
    api_key_sealed: Mapped[str | None] = mapped_column(Text)
    api_key_hint: Mapped[str] = mapped_column(String(8), nullable=False, default="")
    timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    answer_timeout_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    max_input_chars: Mapped[int] = mapped_column(Integer, nullable=False)
    # Data sent to it leaves Rite's network (a hosted provider).
    outside_network: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # How it is asked for JSON: json_schema, json_object, or prompt (instructions only).
    structured_output: Mapped[str] = mapped_column(String(16), nullable=False)
    # Marked by an Admin as fit to plan, write tests and write code: only such a model can be
    # linked to the SDLC Service's Planner, QA test writer and Coder.
    fit_for_coding: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=expression.false()
    )
    # Bumped on every change: gateways built on an older revision are replaced.
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # The test it passed before it was last saved: {ok, detail, latency_ms, at}.
    last_test: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    updated_by: Mapped[str] = mapped_column(String(120), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
