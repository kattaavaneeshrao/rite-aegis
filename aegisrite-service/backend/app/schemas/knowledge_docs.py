import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Reason

# 10 MB of file, as base64.
MAX_BASE64 = 14_000_000


class KnowledgeDocumentRead(BaseModel):
    """One of an application's documents in the knowledge base, as kb describes it."""

    document_id: uuid.UUID
    external_ref: str
    doc_type: str
    title: str | None = None
    status: str
    chunk_count: int = 0
    last_error: str | None = None
    quarantine_reason: str | None = None
    indexed_at: datetime | None = None
    updated_at: datetime


class KnowledgeUpload(BaseModel):
    """A runbook or manual to add (story A-05): the file's name, its content as base64, and why."""

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=200, pattern=r"^[^/\\]+$")
    content_base64: str = Field(min_length=1, max_length=MAX_BASE64)
    content_type: str | None = Field(default=None, max_length=120)
    doc_type: Literal["runbook", "manual"] = "runbook"
    title: str | None = Field(default=None, max_length=300)
    reason: Reason


class KnowledgeUploaded(BaseModel):
    document_id: uuid.UUID | None
    outcome: str
    chunks: int
    reason: str | None = None


class KnowledgeRemove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason
