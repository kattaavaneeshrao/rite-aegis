"""Aegis's own platform health: what the console shows outside any application's environment."""

from typing import Literal

from pydantic import BaseModel


class AegisDatabaseRead(BaseModel):
    """How Aegis's own PostgreSQL is doing, read through the connection Aegis already uses."""

    status: Literal["ok", "warn", "down"]
    reasons: list[str]  # plain sentences: why it is not ok, or "Everything looks normal"
    checked_at: str
    round_trip_ms: float | None = None
    version: str | None = None
    size_bytes: int | None = None
    connections_used: int | None = None
    connections_max: int | None = None
    longest_query_seconds: float | None = None
    longest_transaction_seconds: float | None = None
    oldest_idle_in_transaction_seconds: float | None = None
    replicas: int | None = None
    schema_current: str | None = None
    schema_head: str | None = None
