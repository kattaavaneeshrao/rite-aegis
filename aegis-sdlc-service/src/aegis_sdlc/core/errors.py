"""The one exception the HTTP layer renders as an error envelope."""

from __future__ import annotations

from aegis_sdlc.core.json_types import JsonValue


class AppError(Exception):
    """An expected failure with a stable machine-readable code.

    Args:
        status_code: HTTP status the API answers with.
        code: Stable, documented error code (part of the contract).
        message: Human-readable explanation; never contains secrets or stack traces.
        details: Extra structured context for the caller.
    """

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details: dict[str, JsonValue] = details or {}
