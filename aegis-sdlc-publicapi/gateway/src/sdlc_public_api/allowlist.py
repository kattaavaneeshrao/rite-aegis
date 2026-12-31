"""The per-client repository allow-list: the operator's file plus changes made at run time through the API.

The file (`PUBLIC_API_REPOSITORIES_FILE`, read on every request) is the operator's list and is read-only to the
gateway. What `POST /v1/repositories/register` and `/remove` change is kept in Redis (which the compose file persists with
an append-only file), as two sets per client: repositories added, and repositories removed.

When the file is set it is a hard upper bound: the caller that the list restricts cannot extend it. A client may use
`file - removed`, and a register for a repository the file does not list is refused (the route checks
`operator_permits`; whatever an earlier version added to Redis is ignored). When no file is set there is no operator
bound and a client may use `added - removed`. Registering a repository takes it out of the removed set; removing it puts it
there, so a repository that the file lists can be taken away (and registered again) too.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from redis.asyncio import Redis

logger = logging.getLogger(__name__)


class AllowListUnavailableError(Exception):
    """The run-time part of the allow-list could not be read or written (Redis is down)."""


def normalise_repository(entry: str) -> str:
    """The stored form of `host/owner/name`: lower case, with the contract's host name (`github`, not `github.com`)."""
    value = entry.strip().lower()
    # The contract names the host `github`; operators naturally write `github.com`.
    if value.startswith("github.com/"):
        return "github/" + value[len("github.com/") :]
    return value


def repository_key(host: str, owner: str, name: str) -> str:
    """`host/owner/name`, normalised: the form used for the allow-list and the daily counter."""
    return f"{host}/{owner}/{name}".strip().lower()


def _from_file(path: Path | None, client_id: str) -> set[str]:
    if path is None:
        return set()
    try:
        document: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.error("repositories file %s is unreadable; using only the repositories registered through the API", path)
        return set()
    entries = document.get(client_id) if isinstance(document, dict) else None
    if not isinstance(entries, list):
        return set()
    return {normalise_repository(entry) for entry in entries if isinstance(entry, str)}


def _added_key(client_id: str) -> str:
    return f"allow:added:{client_id}"


def _removed_key(client_id: str) -> str:
    return f"allow:removed:{client_id}"


def _text(value: bytes | str) -> str:
    return value.decode() if isinstance(value, bytes) else value


class AllowList:
    """What each client may open pull requests in.

    Args:
        redis: Where run-time changes are kept.
        file: Gives the allow-list file (None: no file), asked on every call so a change to the file or setting counts.
    """

    def __init__(self, redis: Redis, file: Callable[[], Path | None]) -> None:
        self._redis = redis
        self._file = file

    def operator_permits(self, client_id: str, key: str) -> bool:
        """Whether the operator's file allows a register of this repository (always True when no file is set)."""
        path = self._file()
        return path is None or normalise_repository(key) in _from_file(path, client_id)

    async def allowed(self, client_id: str) -> set[str]:
        """The repositories this client may use: with a file, its list minus the removed ones; without one, the added minus the removed.

        Raises:
            AllowListUnavailableError: Redis could not be read.
        """
        try:
            added = await self._redis.smembers(_added_key(client_id))
            removed = await self._redis.smembers(_removed_key(client_id))
        except Exception as exc:
            logger.error("allow-list changes unreadable: %s", type(exc).__name__)
            raise AllowListUnavailableError from exc
        path = self._file()
        # a file is the upper bound: what was added through the API only counts when there is no file
        base = _from_file(path, client_id) if path is not None else {_text(v) for v in added}
        return base - {_text(v) for v in removed}

    async def add(self, client_id: str, key: str) -> None:
        """Allow a repository (`host/owner/name`) for a client.

        Raises:
            AllowListUnavailableError: Redis could not be written.
        """
        await self._change(client_id, _added_key(client_id), _removed_key(client_id), normalise_repository(key))

    async def remove(self, client_id: str, key: str) -> None:
        """Stop allowing a repository for a client, even when the file lists it.

        Raises:
            AllowListUnavailableError: Redis could not be written.
        """
        await self._change(client_id, _removed_key(client_id), _added_key(client_id), normalise_repository(key))

    async def _change(self, client_id: str, put_in: str, take_from: str, key: str) -> None:
        try:
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.sadd(put_in, key)
                pipe.srem(take_from, key)
                await pipe.execute()
        except Exception as exc:
            logger.error("allow-list change not saved: %s", type(exc).__name__)
            raise AllowListUnavailableError from exc
