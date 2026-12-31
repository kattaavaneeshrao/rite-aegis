"""Loading and saving what the rule-free checks learn (story 07): templates and baselines; and
the hourly template counts the console's Log Patterns view reads (console plan C3)."""

import uuid
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.signal_state import (
    LogTemplate,
    LogTemplateCount,
    SignalBaseline,
    SignalSource,
    TableFreshness,
)
from app.signals.anomaly.freshness import LoadKey
from app.signals.anomaly.rates import Baseline, BaselineKey
from app.signals.anomaly.templates import HourCount, HourKey, TemplateKey, TemplateRecord

# Hourly template counts are kept this long: a week of normal, and the day being judged.
TEMPLATE_COUNT_DAYS = 8


async def load_state(
    session_factory: async_sessionmaker[AsyncSession], products: Iterable[str]
) -> tuple[list[tuple[TemplateKey, TemplateRecord]], list[tuple[BaselineKey, Baseline]]]:
    keys = list(products)
    async with session_factory() as session:
        templates = [
            (
                (t.product, t.environment, t.component, t.template_id),
                TemplateRecord(t.template, t.first_seen, t.last_seen, t.count, dirty=False),
            )
            for t in (
                await session.execute(select(LogTemplate).where(LogTemplate.product.in_(keys)))
            ).scalars()
        ]
        baselines = [
            (
                (b.product, b.environment, b.component, b.hour),
                # The day it was last saved is the last day counted in it.
                Baseline(
                    b.lines_per_minute,
                    b.errors_per_minute,
                    b.samples,
                    last_day=b.updated_at.astimezone(UTC).date(),
                ),
            )
            for b in (
                await session.execute(
                    select(SignalBaseline).where(SignalBaseline.product.in_(keys))
                )
            ).scalars()
        ]
    return templates, baselines


async def save_templates(
    session_factory: async_sessionmaker[AsyncSession],
    records: Iterable[tuple[TemplateKey, TemplateRecord]],
) -> int:
    rows = [
        {
            "id": uuid.uuid4(),
            "product": p,
            "environment": e,
            "component": c[:128],
            "template_id": tid,
            "template": r.template,
            "first_seen": r.first_seen,
            "last_seen": r.last_seen,
            "count": r.count,
        }
        for (p, e, c, tid), r in records
    ]
    if not rows:
        return 0
    stmt = insert(LogTemplate).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["product", "environment", "component", "template_id"],
        set_={
            "first_seen": func.least(LogTemplate.first_seen, stmt.excluded.first_seen),
            "last_seen": func.greatest(LogTemplate.last_seen, stmt.excluded.last_seen),
            "count": func.greatest(LogTemplate.count, stmt.excluded.count),
        },
    )
    async with session_factory() as session:
        await session.execute(stmt)
        await session.commit()
    return len(rows)


async def save_template_counts(
    session_factory: async_sessionmaker[AsyncSession],
    counts: Iterable[tuple[HourKey, HourCount]],
) -> int:
    """Upsert hourly counts. A count only goes up: after a restart this process counts the
    hour from zero again, and must not lower what an earlier one saved."""
    rows = [
        {
            "id": uuid.uuid4(),
            "product": p,
            "environment": e,
            "component": c[:128],
            "template_id": tid,
            "hour": hour,
            "template": n.template,
            "count": n.count,
        }
        for (p, e, c, tid, hour), n in counts
    ]
    if not rows:
        return 0
    stmt = insert(LogTemplateCount).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["product", "environment", "component", "template_id", "hour"],
        set_={
            "template": stmt.excluded.template,
            "count": func.greatest(LogTemplateCount.count, stmt.excluded.count),
        },
    )
    async with session_factory() as session:
        await session.execute(stmt)
        await session.commit()
    return len(rows)


async def prune_template_counts(
    session_factory: async_sessionmaker[AsyncSession], now: datetime
) -> None:
    cutoff = now - timedelta(days=TEMPLATE_COUNT_DAYS)
    async with session_factory() as session:
        await session.execute(delete(LogTemplateCount).where(LogTemplateCount.hour < cutoff))
        await session.commit()


async def save_last_loads(
    session_factory: async_sessionmaker[AsyncSession],
    loads: Iterable[tuple[LoadKey, datetime]],
) -> int:
    """Upsert each table's last finished load; an older one never replaces a newer one."""
    rows = [
        {"id": uuid.uuid4(), "product": p, "environment": e, "entity": t[:128], "last_load_at": at}
        for (p, e, t), at in loads
    ]
    if not rows:
        return 0
    stmt = insert(TableFreshness).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["product", "environment", "entity"],
        set_={
            "last_load_at": func.greatest(TableFreshness.last_load_at, stmt.excluded.last_load_at),
            "updated_at": func.now(),
        },
    )
    async with session_factory() as session:
        await session.execute(stmt)
        await session.commit()
    return len(rows)


async def save_source_states(
    session_factory: async_sessionmaker[AsyncSession], states: Iterable[dict[str, object]]
) -> None:
    """Upsert each log source's state (keys: product, environment, state, events_published,
    consecutive_failures, last_success_at, last_error, checked_at)."""
    rows = [{"id": uuid.uuid4(), **state} for state in states]
    if not rows:
        return
    stmt = insert(SignalSource).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["product", "environment"],
        set_={
            column: stmt.excluded[column]
            for column in (
                "state",
                "events_published",
                "consecutive_failures",
                "last_success_at",
                "last_error",
                "checked_at",
            )
        },
    )
    async with session_factory() as session:
        await session.execute(stmt)
        await session.commit()


async def save_baselines(
    session_factory: async_sessionmaker[AsyncSession],
    baselines: Iterable[tuple[BaselineKey, Baseline]],
) -> int:
    rows = [
        {
            "id": uuid.uuid4(),
            "product": p,
            "environment": e,
            "component": c[:128],
            "hour": hour,
            "lines_per_minute": b.lines_per_minute,
            "errors_per_minute": b.errors_per_minute,
            "samples": b.samples,
        }
        for (p, e, c, hour), b in baselines
    ]
    if not rows:
        return 0
    stmt = insert(SignalBaseline).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["product", "environment", "component", "hour"],
        set_={
            "lines_per_minute": stmt.excluded.lines_per_minute,
            "errors_per_minute": stmt.excluded.errors_per_minute,
            "samples": func.greatest(SignalBaseline.samples, stmt.excluded.samples),
            "updated_at": func.now(),
        },
    )
    async with session_factory() as session:
        await session.execute(stmt)
        await session.commit()
    return len(rows)
