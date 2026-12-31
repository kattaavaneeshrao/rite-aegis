"""The facts commentary and shift reports are written from (console plan C7): counts, open
incidents, approvals waiting, new and rising log patterns, services that aren't up, and the
databases on the map (database monitoring). Never
raw log lines; a pattern's template is already masked, and the gateway redacts it again.
"""

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.approval import Approval
from app.models.incident import TERMINAL_STATES, Incident
from app.models.system_map import ComponentProbe
from app.repositories.product_repo import ProductRepository
from app.schemas.health import DatabaseRead
from app.services.db_health import database_reads
from app.services.health_reads import component_services, log_patterns_of, source_of
from app.services.system_health import Service

MOST_INCIDENTS = 15
MOST_PATTERNS = 10
TEMPLATE_CHARS = 200
# A log source is "up"; a component judged from its own lines is "logging" when it is sending them.
# Both are healthy. Anything else (errors, silent, quiet, degraded, down, unknown) is worth a word.
HEALTHY_STATES = frozenset({"up", "logging"})


def down_boxes(probes: Iterable[ComponentProbe], now: datetime) -> list[dict[str, str]]:
    """The boxes on the map whose last probe failed, as facts. A result older than a few of its
    intervals means nobody is probing the box now and says nothing, as on the map."""
    return [
        {"name": probe.component_id, "state": "down", "detail": probe.detail}
        for probe in probes
        if not probe.ok
        and now - probe.checked_at <= timedelta(seconds=3 * probe.interval_seconds + 60)
    ]


def database_facts(reads: Iterable[DatabaseRead]) -> list[dict[str, Any]]:
    """The map's databases as facts: the status says ok, slow, pool_high, down or waiting, and
    the numbers beside it are for the sentence, not for telling whether anything changed (see
    `digest`)."""
    return [
        {
            "name": d.name,
            "engine": d.engine,
            "status": d.status,
            "response_ms": d.response_ms,
            "usual_ms": d.usual_ms,
            "ratio": d.ratio,
            "sessions_pct": d.sessions_pct,
        }
        for d in reads
    ]


def split_services(services: list[Service]) -> tuple[list[dict[str, str]], int]:
    """The services that are not healthy, as facts, and how many are."""
    not_up = [
        {"name": s.name, "state": s.state, "detail": s.detail}
        for s in services
        if s.state not in HEALTHY_STATES
    ]
    return not_up, sum(1 for s in services if s.state in HEALTHY_STATES)


async def gather_facts(
    session: AsyncSession, product: str, environment: str, *, since: datetime, now: datetime
) -> dict[str, Any]:
    scope = (Incident.product == product, Incident.environment == environment)
    open_rows = await session.execute(
        select(Incident)
        .where(*scope, Incident.status.not_in(TERMINAL_STATES))
        .order_by(Incident.first_seen_at.desc())
        .limit(MOST_INCIDENTS)
    )
    open_incidents = [
        {
            "rule": i.rule_id,
            "title": i.title,
            "priority": i.priority,
            "status": i.status,
            "entity": i.entity,
            "open_minutes": int((now - i.first_seen_at).total_seconds() // 60),
        }
        for i in open_rows.scalars()
    ]
    opened = await session.scalar(
        select(func.count()).select_from(Incident).where(*scope, Incident.first_seen_at >= since)
    )
    resolved = await session.scalar(
        select(func.count())
        .select_from(Incident)
        .where(*scope, Incident.closed_at.is_not(None), Incident.closed_at >= since)
    )
    waiting = await session.execute(
        select(Approval).where(
            Approval.product == product,
            Approval.environment == environment,
            Approval.state == "pending",
        )
    )
    approvals = [
        {
            "action": a.action_code,
            "entity": a.entity,
            "waiting_minutes": int((now - a.requested_at).total_seconds() // 60),
        }
        for a in waiting.scalars()
    ]
    patterns = [
        {
            "component": p.component,
            "template": p.template[:TEMPLATE_CHARS],
            "status": p.status,
            "last_hour": p.last_hour,
        }
        for p in await log_patterns_of(session, product, environment, now)
        if p.status != "SAME"
    ][:MOST_PATTERNS]
    source = await source_of(session, product, environment, now)
    services = [source] if source else []
    services += await component_services(session, product, environment, now)
    not_up, services_up = split_services(services)
    environment_row = await ProductRepository(session).get_environment(product, environment)
    databases: list[dict[str, Any]] = []
    if environment_row is not None:
        databases = database_facts(await database_reads(session, product, environment_row, now))
        probes = await session.scalars(
            select(ComponentProbe).where(ComponentProbe.environment_id == environment_row.id)
        )
        not_up += down_boxes(probes, now)
    return {
        "product": product,
        "environment": environment,
        "from": since.isoformat(),
        "to": now.isoformat(),
        "incidents_opened": int(opened or 0),
        "incidents_resolved": int(resolved or 0),
        "open_incidents": open_incidents,
        "approvals_waiting": approvals,
        "log_patterns": patterns,
        "services_not_up": not_up,
        "services_up": services_up,
        "databases": databases,
    }


# The raw database numbers move with every probe; a database's status (ok, slow, pool_high...)
# is what says whether its situation changed.
MOVING = {
    "from",
    "to",
    "open_minutes",
    "waiting_minutes",
    "response_ms",
    "usual_ms",
    "ratio",
    "sessions_pct",
}


def _stable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _stable(v) for k, v in value.items() if k not in MOVING}
    if isinstance(value, list):
        return [_stable(v) for v in value]
    return value


def digest(facts: dict[str, Any]) -> str:
    """The same for the same situation: the window's times and the ages that grow every minute
    are left out, so an unchanged environment isn't written about again."""
    return hashlib.sha256(
        json.dumps(_stable(facts), sort_keys=True, default=str).encode()
    ).hexdigest()
