import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class AuditActor(BaseModel):
    """Who caused an audited event: a signed-in user, or a named system service."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(..., min_length=1, max_length=128)
    type: Literal["user", "system"]

    @classmethod
    def user(cls, email: str) -> "AuditActor":
        return cls(name=email, type="user")

    @classmethod
    def system(cls, service: str) -> "AuditActor":
        return cls(name=f"system:{service}", type="system")


class AuditBlockRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sequence_number: int
    timestamp: datetime
    event_type: str
    actor: str | None
    actor_type: str | None
    target_type: str | None
    target_id: str | None
    reason: str | None
    payload: dict[str, Any]
    hash_version: int
    prev_hash: str
    block_hash: str


class AuditVerifyResponse(BaseModel):
    valid: bool
    total_blocks: int
    tip_hash: str | None = None
    corrupted_sequence: int | None = None
    verification_message: str
