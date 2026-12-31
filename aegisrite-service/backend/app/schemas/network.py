from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Reason


class HttpHostIn(BaseModel):
    """A host to allow over plain http: a name or IPv4 address, without http:// or a port."""

    model_config = ConfigDict(extra="forbid")

    host: str = Field(min_length=1, max_length=253)
    reason: Reason


class HttpHostRemove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class HttpHostRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    host: str
    reason: str
    added_by: str
    added_at: datetime


class HttpHostsRead(BaseModel):
    # Aegis's own services, allowed in .env; shown, not changed here.
    from_env: list[str]
    hosts: list[HttpHostRead]
