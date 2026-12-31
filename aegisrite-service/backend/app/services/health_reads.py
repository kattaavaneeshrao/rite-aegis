"""The database reads behind the System Health page and the System Map's statuses: the log
source's state and each component's own lines (console plan C5, story M-03)."""

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.signal_state import (
    LogTemplate,
    LogTemplateCount,
    SignalBaseline,
    SignalLine,
    SignalSource,
)
from app.services.app_settings import effective_by_key
from app.services.system_health import (
    NORMAL_DAYS,
    RECENT,
    WINDOW,
    HourRow,
    Pattern,
    Service,
    component_service,
    patterns,
    source_service,
)


async def source_of(
    session: AsyncSession, product: str, environment: str, now: datetime
) -> Service | None:
    """The environment's log source as the signals service last reported it."""
    source = await session.scalar(
        select(SignalSource).where(
            SignalSource.product == product, SignalSource.environment == environment
        )
    )
    if source is None:
        return None
    return source_service(
        environment, source.state, source.checked_at, source.last_success_at, source.last_error, now
    )


async def component_services(
    session: AsyncSession, product: str, environment: str, now: datetime
) -> list[Service]:
    """Each component that logged in the last day, judged from its own lines."""
    recent = SignalLine.time >= now - RECENT
    components = await session.execute(
        select(
            SignalLine.component,
            func.max(SignalLine.time),
            func.count().filter(recent),
            func.count().filter(recent, SignalLine.level.in_(("error", "fatal"))),
        )
        .where(
            SignalLine.product == product,
            SignalLine.environment == environment,
            SignalLine.time >= now - WINDOW,
        )
        .group_by(SignalLine.component)
        .order_by(SignalLine.component)
    )
    usual = dict(
        (
            await session.execute(
                select(SignalBaseline.component, SignalBaseline.lines_per_minute).where(
                    SignalBaseline.product == product,
                    SignalBaseline.environment == environment,
                    SignalBaseline.hour == now.hour,
                )
            )
        )
        .tuples()
        .all()
    )
    silence = timedelta(
        seconds=(await effective_by_key(session, product, environment))["silence_seconds"]
    )
    return [
        component_service(component, last, lines, errors, usual.get(component), now, silence)
        for component, last, lines, errors in components.tuples()
    ]


async def log_patterns_of(
    session: AsyncSession, product: str, environment: str, now: datetime
) -> list[Pattern]:
    """Warn and error templates seen in the last 24 hours: new, rising against the 6 days
    before, or the same as usual (console plan C3)."""
    since = now - WINDOW - timedelta(days=NORMAL_DAYS, hours=1)
    counts = await session.execute(
        select(LogTemplateCount).where(
            LogTemplateCount.product == product,
            LogTemplateCount.environment == environment,
            LogTemplateCount.hour >= since,
        )
    )
    rows = [
        HourRow(c.component, c.template_id, c.hour, c.template, c.count) for c in counts.scalars()
    ]
    learned = (
        await session.execute(
            select(
                LogTemplate.component,
                LogTemplate.template_id,
                LogTemplate.first_seen,
                LogTemplate.muted_at,
            ).where(LogTemplate.product == product, LogTemplate.environment == environment)
        )
    ).all()
    first_seen = {(component, tid): seen for component, tid, seen, _ in learned}
    muted = frozenset((component, tid) for component, tid, _, at in learned if at is not None)
    return patterns(
        rows,
        now=now,
        first_seen=first_seen,
        new_within=timedelta(hours=settings.new_error_lookback_hours),
        rise_factor=settings.rate_spike_factor,
        muted=muted,
    )
