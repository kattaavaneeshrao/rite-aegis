import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.common import Reason


class EnvironmentRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    display_order: int
    mode: str


class EnvironmentUpdate(BaseModel):
    """An environment's mode (Shadow, Supervised or Autonomous), its key, or both."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["shadow", "supervised", "autonomous"] | None = None
    # a new key; refused while incidents, approvals or code fixes run in the environment
    key: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    reason: Reason

    @model_validator(mode="after")
    def _something(self) -> "EnvironmentUpdate":
        if self.mode is None and self.key is None:
            raise ValueError("give a mode, a key, or both")
        return self


class ProductUpdate(BaseModel):
    """An application's display name, its key, or both."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=128)
    # a new key; refused while incidents, approvals or code fixes run for the application
    key: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{1,31}$")
    reason: Reason

    @model_validator(mode="after")
    def _something(self) -> "ProductUpdate":
        if self.name is None and self.key is None:
            raise ValueError("give a name, a key, or both")
        return self


class RegistryDelete(BaseModel):
    """Deleting an application or environment: the person types its key back, and says why."""

    model_config = ConfigDict(extra="forbid")

    confirm: str = Field(min_length=1, max_length=64)
    reason: Reason


class RegistryDeleted(BaseModel):
    """What a delete did. `removed`: nothing referred to it, so it is gone and its key is free.
    `kept_as_history`: it had incidents, so it is hidden everywhere and kept in the database."""

    kind: Literal["removed", "kept_as_history"]
    key: str
    incidents_kept: int
    rows_removed: dict[str, int]
    workflows_stopped: int
    notes: list[str]


class EnvironmentCreate(BaseModel):
    """An environment of the product for Aegis to watch, e.g. DEV or STALLION_PROD."""

    key: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    reason: Reason


class ProductCreate(BaseModel):
    """An application for Aegis to monitor (story 34): its key, e.g. CONVERRITE, and its name."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{1,31}$")
    name: str = Field(min_length=1, max_length=128)
    reason: Reason


class AllowListUpdate(BaseModel):
    """The action codes the planning agent may propose and run for the application."""

    model_config = ConfigDict(extra="forbid")

    actions: list[str] = Field(max_length=64)
    reason: Reason


class AllowListRead(BaseModel):
    product: str
    actions: list[str]


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    key: str
    name: str
    environments: list[EnvironmentRead]


class ProductChanged(BaseModel):
    """An edited application, with what the edit could not change outside the database."""

    product: ProductRead
    notes: list[str]
