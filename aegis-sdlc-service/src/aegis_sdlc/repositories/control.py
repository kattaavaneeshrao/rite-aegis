"""Operator switches: the global stop and each client's stop."""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.models.tables import Client, Control

GLOBAL_KEY = "global"


async def get_global(session: AsyncSession) -> Control:
    """Return the `global` row (the migration inserts it), row-locked until the transaction ends."""
    row = await session.scalar(
        sa.select(Control)
        .where(Control.key == GLOBAL_KEY)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise RuntimeError("the control row `global` is missing; run the migrations")
    return row


async def is_globally_stopped(session: AsyncSession) -> bool:
    """True while all work is paused."""
    return bool(await session.scalar(sa.select(Control.stopped).where(Control.key == GLOBAL_KEY)))


async def stopped_client_ids(session: AsyncSession) -> set[str]:
    """Ids of the clients whose work is paused."""
    return set((await session.scalars(sa.select(Client.id).where(Client.stopped.is_(True)))).all())
