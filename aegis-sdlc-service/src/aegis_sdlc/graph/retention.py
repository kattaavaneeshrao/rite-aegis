"""Deleting the LangGraph checkpoints of work items that ended long enough ago (FR-STA-04).

A work item's checkpoints are its graph thread (`<work item id>`) and its agents' threads (`<work item id>:...`). They
are deleted `checkpoint_retention_days` after the item reached a terminal status; the step log (audit ledger) and the
sub ledger stay. LangGraph's tables are read and written with plain SQL here: the checkpointer only deletes one
thread at a time.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import sqlalchemy as sa
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import TERMINAL_STATUSES

# items per tick (a backlog is worked off over several ticks)
BATCH = 50
_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")
logger = logging.getLogger(__name__)


async def delete_old_checkpoints(
    factory: async_sessionmaker[AsyncSession], *, settings: Settings, now: datetime
) -> int:
    """Delete the checkpoints of up to `BATCH` items that ended before the retention period.

    Returns:
        How many work items' checkpoints were deleted.
    """
    cutoff = now - timedelta(days=settings.checkpoint_retention_days)
    try:
        async with factory() as session, session.begin():
            rows = await session.execute(
                sa.text(
                    "SELECT w.id::text AS id FROM work_items w WHERE w.status = ANY(:ended) "
                    "AND w.updated_at < :cutoff "
                    "AND EXISTS (SELECT 1 FROM checkpoints c WHERE c.thread_id = w.id::text) LIMIT :batch"
                ),
                {"ended": [s.value for s in TERMINAL_STATUSES], "cutoff": cutoff, "batch": BATCH},
            )
            ids = [row.id for row in rows]
            if ids:
                # the item's thread and its agents' threads (`<item>:<run>:<stage>:<n>`): one statement per table
                for table in _TABLES:
                    await session.execute(
                        sa.text(f"DELETE FROM {table} WHERE split_part(thread_id, ':', 1) = ANY(:ids)"),  # noqa: S608
                        {"ids": ids},
                    )
    except ProgrammingError:
        # the checkpoint tables do not exist before the first graph ran
        return 0
    if ids:
        logger.info(
            "old checkpoints deleted",
            extra={"context": {"work_items": len(ids), "retention_days": settings.checkpoint_retention_days}},
        )
    return len(ids)


async def forget_graph(factory: async_sessionmaker[AsyncSession], work_item_id: str) -> None:
    """Delete one work item's graph and its agents' threads (the earlier pipeline carries the item now: its graph would
    be out of date; when the graph takes the item back, it starts from the item's history)."""
    try:
        async with factory() as session, session.begin():
            for table in _TABLES:
                await session.execute(
                    sa.text(f"DELETE FROM {table} WHERE split_part(thread_id, ':', 1) = :id"),  # noqa: S608
                    {"id": work_item_id},
                )
    except ProgrammingError:
        # the checkpoint tables do not exist before the first graph ran
        return


async def forget_agent_turns(
    factory: async_sessionmaker[AsyncSession], work_item_id: str, stage_run_id: str
) -> None:
    """Delete the turn-by-turn checkpoints of the agents of one stage run, once their result is in the work item's
    graph: they exist to continue an agent its worker lost, and they hold what the agent read (code excerpts,
    redacted) that the graph does not need."""
    try:
        async with factory() as session, session.begin():
            for table in _TABLES:
                await session.execute(
                    sa.text(f"DELETE FROM {table} WHERE thread_id LIKE :prefix"),  # noqa: S608
                    {"prefix": f"{work_item_id}:{stage_run_id}:%"},
                )
    except ProgrammingError:
        return
