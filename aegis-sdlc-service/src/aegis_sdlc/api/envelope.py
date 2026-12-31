"""The response envelope every endpoint except `jwks.json` uses."""

from __future__ import annotations

from pydantic import BaseModel, Field

from aegis_sdlc.core.json_types import JsonValue


class ErrorDetail(BaseModel):
    """Why a request failed."""

    code: str
    message: str
    details: dict[str, JsonValue] = Field(default_factory=dict)


class APIResponse[T](BaseModel):
    """`{"success", "data", "error"}`: exactly one of `data` and `error` is set."""

    success: bool
    data: T | None = None
    error: ErrorDetail | None = None
