"""The one alias for JSON of unknown shape (step-log inputs, event payloads, claims, key sets)."""

from __future__ import annotations

type JsonValue = str | int | float | bool | list[JsonValue] | dict[str, JsonValue] | None
