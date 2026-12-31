import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.auth import EMAIL_PATTERN, UserRole
from app.schemas.common import Reason


class PersonRead(BaseModel):
    """Someone who may use Aegis, as People lists them. Never their password."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    name: str
    roles: list[str]
    active: bool
    has_password: bool
    must_change_password: bool
    locked_until: datetime | None
    last_sign_in_at: datetime | None
    created_by: str
    created_at: datetime
    updated_by: str
    updated_at: datetime


class PersonCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=3, max_length=254, pattern=EMAIL_PATTERN)
    name: str = Field(min_length=1, max_length=128)
    roles: list[UserRole] = Field(min_length=1, max_length=5)
    reason: Reason


class DirectoryPersonRead(BaseModel):
    """Someone in the company directory an Admin may add."""

    name: str
    email: str
    job_title: str | None = None
    department: str | None = None


class PersonUpdate(BaseModel):
    """What an Admin changes about a person; anything left out stays."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    roles: list[UserRole] | None = Field(default=None, min_length=1, max_length=5)
    active: bool | None = None
    reason: Reason


class ResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class LinkRead(BaseModel):
    """A one-time link's token, shown to the Admin once to hand on. The console makes the
    address from it."""

    token: str
    purpose: str
    expires_at: datetime


class PersonAdded(BaseModel):
    person: PersonRead
    # None when password sign-in is off: they sign in with Microsoft.
    link: LinkRead | None = None


class PasswordReset(BaseModel):
    person: PersonRead
    link: LinkRead
