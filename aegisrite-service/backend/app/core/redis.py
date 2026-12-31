"""The connection to Redis, which holds console sign-in sessions (decision E3, revised)."""

from redis.asyncio import Redis

from app.core.config import settings

_client: Redis | None = None


def get_redis() -> Redis:
    """One client for the process; it connects on first use."""
    global _client
    if _client is None:
        timeout = settings.redis_timeout_ms / 1000
        _client = Redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_timeout=timeout,
            socket_connect_timeout=timeout,
            **settings.redis_ssl_args,
        )
    return _client
