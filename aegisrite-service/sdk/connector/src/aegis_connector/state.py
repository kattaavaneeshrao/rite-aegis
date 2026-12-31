"""Where a connector instance remembers how far it has read (its cursor, "the bookmark").

The runner saves the cursor only after the events were published, so a crash can cause a repeat read but
never a gap: at-least-once delivery, with deterministic event ids to drop the repeats.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Protocol

from aegis_connector.errors import ConfigError

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class CursorStore(Protocol):
    async def load(self, instance_id: str) -> str | None: ...

    async def save(self, instance_id: str, cursor: str) -> None: ...


class MemoryCursorStore:
    """Forgets everything on exit. For tests and for ``--once`` runs that should start fresh."""

    def __init__(self) -> None:
        self._cursors: dict[str, str] = {}

    async def load(self, instance_id: str) -> str | None:
        return self._cursors.get(instance_id)

    async def save(self, instance_id: str, cursor: str) -> None:
        self._cursors[instance_id] = cursor


class FileCursorStore:
    """One small JSON file per instance, replaced atomically so a crash never leaves a half-written cursor."""

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    def _path(self, instance_id: str) -> Path:
        if not _SAFE_ID.match(instance_id):
            raise ConfigError(f"instance id {instance_id!r} cannot be used as a file name")
        return self._directory / f"{instance_id}.cursor.json"

    async def load(self, instance_id: str) -> str | None:
        return await asyncio.to_thread(self._load, self._path(instance_id))

    async def save(self, instance_id: str, cursor: str) -> None:
        await asyncio.to_thread(self._save, self._path(instance_id), cursor)

    @staticmethod
    def _load(path: Path) -> str | None:
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError) as error:
            raise ConfigError(
                f"the cursor file {path} is unreadable: {error}",
                hint="delete it to start again from the configured lookback",
            ) from error
        cursor = document.get("cursor") if isinstance(document, dict) else None
        if not isinstance(cursor, str):
            raise ConfigError(f"the cursor file {path} has no cursor", hint="delete it to start again")
        return cursor

    @staticmethod
    def _save(path: Path, cursor: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps({"cursor": cursor}), encoding="utf-8")
        temporary.replace(path)
