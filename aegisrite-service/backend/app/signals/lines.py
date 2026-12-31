"""Recent lines for the console's log stream (console plan C2).

The pre-filter hands every normalised signal to a `LineBuffer`; the signals service writes the
buffer to `signal_lines` every SIGNAL_LINES_FLUSH_SECONDS and prunes lines older than
SIGNAL_LINES_RETENTION_HOURS. Lines are already redacted (ingest refuses any that aren't).

This is a view for people, not a record: if Postgres is slow the oldest waiting lines are
dropped (counted), and lines waiting when the service stops are not written. Writes are
idempotent by signal id, so lines read again after a restart are not doubled.
"""

import logging
from collections import deque
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from aegis_connector.events import SignalEvent
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.signal_state import SignalLine
from app.signals.prefilter import evidence_line

logger = logging.getLogger(__name__)


def line_row(event: SignalEvent) -> dict[str, Any]:
    """A `signal_lines` row for a normalised signal."""
    line = evidence_line(event)
    entity = event.entity_id
    return {
        "id": event.id,
        "product": event.product,
        "environment": event.environment,
        "component": (line.component or "-")[:128],
        "level": line.level.lower()[:16] if line.level else None,
        "time": line.time,
        "entity": entity[:128] if entity else None,
        "request_id": line.request_id[:128] if line.request_id else None,
        "text": line.line,
    }


class LineBuffer:
    """Lines waiting to be written, at most `capacity`; when full the oldest go first."""

    def __init__(self, capacity: int) -> None:
        self._rows: deque[dict[str, Any]] = deque(maxlen=capacity)
        self.dropped = 0

    def add(self, event: SignalEvent) -> None:
        self._append(line_row(event))

    def take(self) -> list[dict[str, Any]]:
        rows = list(self._rows)
        self._rows.clear()
        return rows

    def put_back(self, rows: Sequence[dict[str, Any]]) -> None:
        """Rows a failed write took, in front of anything that arrived meanwhile (still at most
        `capacity`: the oldest are dropped)."""
        newer = list(self._rows)
        self._rows.clear()
        for row in [*rows, *newer]:
            self._append(row)

    def _append(self, row: dict[str, Any]) -> None:
        if len(self._rows) == self._rows.maxlen:
            self.dropped += 1
        self._rows.append(row)

    def __len__(self) -> int:
        return len(self._rows)


async def save_lines(
    session_factory: async_sessionmaker[AsyncSession], rows: Sequence[dict[str, Any]]
) -> int:
    if not rows:
        return 0
    # Postgres takes at most 32767 bind parameters per statement; 9 columns a row.
    async with session_factory() as session:
        for start in range(0, len(rows), 3000):
            stmt = insert(SignalLine).values(list(rows[start : start + 3000]))
            await session.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
        await session.commit()
    return len(rows)


async def prune_lines(session_factory: async_sessionmaker[AsyncSession], before: datetime) -> int:
    async with session_factory() as session:
        result = await session.execute(delete(SignalLine).where(SignalLine.time < before))
        await session.commit()
    return int(getattr(result, "rowcount", 0) or 0)
