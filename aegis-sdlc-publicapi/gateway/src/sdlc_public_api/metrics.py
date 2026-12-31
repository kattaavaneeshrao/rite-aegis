"""Counters for the operators' scraper (`GET /metrics`), kept in Redis so every worker process adds to the same ones.

Recording never fails a request: a counter that cannot be written is lost, and a warning is logged.
"""

from __future__ import annotations

import logging

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

_REQUESTS = "metrics:requests"
_REFUSALS = "metrics:refusals"

# the route groups requests are counted under (never the raw path: it holds ids)
ROUTE_GROUPS: tuple[tuple[str, str], ...] = (
    ("/v1/work-items", "work_items"),
    ("/v1/repositories/", "repositories"),
    ("/v1/incidents/", "incidents"),
    ("/v1/events", "events"),
    ("/v1/client-events", "client_events"),
    ("/api/v1/internal/llm/", "llm"),
    ("/api/v1/sdlc/", "sdlc_calls"),
)


def route_group(path: str) -> str:
    """The group a path is counted under: `work_items`, `llm`, ... or `other`."""
    for prefix, group in ROUTE_GROUPS:
        if path.startswith(prefix):
            return group
    return "other"


async def count_request(redis: Redis, group: str, status: int) -> None:
    """One more answered request of this route group and status."""
    await _incr(redis, _REQUESTS, f"{group}|{status}")


async def count_refusal(redis: Redis, code: str) -> None:
    """One more request the gateway refused with this code (`bad_signature`, `rate_limited`, ...)."""
    await _incr(redis, _REFUSALS, code)


async def _incr(redis: Redis, key: str, field: str) -> None:
    try:
        await redis.hincrby(key, field, 1)
    except (RedisError, OSError) as exc:
        logger.warning("metric not recorded", extra={"context": {"error": type(exc).__name__}})


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


async def render(redis: Redis) -> str:
    """The counters in Prometheus' text format.

    Raises:
        Exception: Redis could not be read (the route answers 503).
    """
    requests = await redis.hgetall(_REQUESTS)
    refusals = await redis.hgetall(_REFUSALS)
    lines = [
        "# HELP public_api_requests_total Requests answered, by route group and status.",
        "# TYPE public_api_requests_total counter",
    ]
    for field, value in sorted((_text(k), _text(v)) for k, v in requests.items()):
        group, _, status = field.partition("|")
        lines.append(f'public_api_requests_total{{route="{_label(group)}",status="{_label(status)}"}} {value}')
    lines += [
        "# HELP public_api_refusals_total Requests the gateway refused, by code.",
        "# TYPE public_api_refusals_total counter",
    ]
    for field, value in sorted((_text(k), _text(v)) for k, v in refusals.items()):
        lines.append(f'public_api_refusals_total{{code="{_label(field)}"}} {value}')
    return "\n".join(lines) + "\n"
