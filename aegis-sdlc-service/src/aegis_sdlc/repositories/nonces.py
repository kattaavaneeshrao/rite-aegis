"""Single-use request token ids."""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.models.tables import RequestNonce


async def claim(session: AsyncSession, *, jti: str, client_id: str, expires_at: datetime) -> bool:
    """Record a `jti`. Returns False if it was already used, so the request is a replay.

    The insert decides atomically, so two concurrent replays cannot both succeed.
    """
    inserted = await session.scalar(
        insert(RequestNonce)
        .values(jti=jti, client_id=client_id, expires_at=expires_at)
        .on_conflict_do_nothing()
        .returning(RequestNonce.jti)
    )
    return inserted is not None


async def purge_expired(session: AsyncSession, now: datetime) -> int:
    """Delete nonces whose token can no longer verify. Returns how many were removed."""
    deleted = await session.scalars(
        sa.delete(RequestNonce).where(RequestNonce.expires_at < now).returning(RequestNonce.jti)
    )
    return len(deleted.all())
