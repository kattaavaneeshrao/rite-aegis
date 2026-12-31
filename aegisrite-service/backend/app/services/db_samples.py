"""The database samples (database monitoring): writing them, keeping 7 days, and reading back a
database's usual response and its recent series."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.db_monitor import BASELINE_DAYS, response_ms, usual_response
from app.models.db_sample import DbSample

KEEP = timedelta(days=BASELINE_DAYS)
SERIES_POINTS = 120


async def add_sample(
    session: AsyncSession,
    *,
    product: str,
    environment: str,
    component_id: str,
    at: datetime,
    ok: bool,
    connect_ms: int | None = None,
    query_ms: int | None = None,
    sessions_used: int | None = None,
    sessions_max: int | None = None,
    own_sessions: int | None = None,
    detail: str | None = None,
) -> None:
    """Add one sample of a component and prune that component's rows older than 7 days."""
    session.add(
        DbSample(
            product=product,
            environment=environment,
            component_id=component_id,
            at=at,
            ok=ok,
            connect_ms=connect_ms,
            query_ms=query_ms,
            sessions_used=sessions_used,
            sessions_max=sessions_max,
            own_sessions=own_sessions,
            detail=detail[:300] if detail else None,
        )
    )
    await session.execute(
        delete(DbSample).where(
            DbSample.product == product,
            DbSample.environment == environment,
            DbSample.component_id == component_id,
            DbSample.at < at - KEEP,
        )
    )


async def usual_by_component(
    session: AsyncSession, now: datetime, *, product: str, environment: str | None = None
) -> dict[tuple[str, str], int | None]:
    """The usual response (None until there are enough samples) of each component that has
    samples, by (environment, component id); one environment, or the product's all."""
    stmt = select(
        DbSample.environment, DbSample.component_id, DbSample.connect_ms, DbSample.query_ms
    ).where(
        DbSample.product == product,
        DbSample.ok.is_(True),
        DbSample.connect_ms.is_not(None),
        DbSample.query_ms.is_not(None),
        DbSample.at >= now - KEEP,
    )
    if environment is not None:
        stmt = stmt.where(DbSample.environment == environment)
    grouped: dict[tuple[str, str], list[int]] = defaultdict(list)
    for env, component, connect, query in (await session.execute(stmt)).all():
        total = response_ms(connect, query)
        if total is not None:
            grouped[(env, component)].append(total)
    return {key: usual_response(values) for key, values in grouped.items()}


async def latest_series(
    session: AsyncSession,
    product: str,
    environment: str,
    component_ids: Iterable[str],
    limit: int = SERIES_POINTS,
) -> dict[str, list[DbSample]]:
    """The last `limit` samples of each component, oldest first."""
    found: dict[str, list[DbSample]] = {}
    for component_id in component_ids:
        rows = (
            await session.scalars(
                select(DbSample)
                .where(
                    DbSample.product == product,
                    DbSample.environment == environment,
                    DbSample.component_id == component_id,
                )
                .order_by(DbSample.at.desc())
                .limit(limit)
            )
        ).all()
        found[component_id] = list(reversed(rows))
    return found
