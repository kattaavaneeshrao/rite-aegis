"""The System Map components Aegis probes (story M-07) and what their last probe saw: read by
the System Health page's Services & Probes tab."""

from datetime import datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations import maps
from app.integrations.boxes import probe_component
from app.models.incident import TERMINAL_STATES, Incident
from app.models.product import Environment
from app.models.system_map import ComponentProbe
from app.schemas.health import ProbeRead
from app.services.app_settings import effective_by_key
from app.signals.probes import probe_targets, shown_address

# Databases have their own section (/health/databases).
OWN_SECTION = ("database",)


async def _probe_incidents(session: AsyncSession, product: str, environment: str) -> dict[str, str]:
    """Open incident id by component id, for incidents whose evidence is the component's probe."""
    rows = await session.execute(
        select(Incident)
        .where(
            Incident.product == product,
            Incident.environment == environment,
            Incident.status.not_in((*TERMINAL_STATES, "SUSPECTED")),
        )
        .order_by(Incident.created_at)
    )
    found: dict[str, str] = {}
    for incident in rows.scalars():
        evidence = (incident.diagnostic_pack or {}).get("evidence")
        for line in evidence if isinstance(evidence, list) else []:
            component = str(line.get("component") or "") if isinstance(line, dict) else ""
            if component.startswith("map/"):
                found[component] = str(incident.id)
    return found


async def probe_reads(
    session: AsyncSession, product: str, environment: Environment, now: datetime
) -> list[ProbeRead]:
    """Each probed component of the saved map, in map order; none when no map is saved."""
    version = await maps.latest(session, environment.id)
    if version is None:
        return []
    targets = [
        t
        for t in probe_targets(product, environment.key, environment.id, version.body)
        if t.type not in OWN_SECTION
    ]
    if not targets:
        return []
    rows = await session.execute(
        select(ComponentProbe).where(ComponentProbe.environment_id == environment.id)
    )
    last = {row.component_id: row for row in rows.scalars()}
    incidents = await _probe_incidents(session, product, environment.key)
    failures_before = (await effective_by_key(session, product, environment.key))[
        "probe_failures_before_incident"
    ]
    found: list[ProbeRead] = []
    for target in targets:
        row = last.get(target.component_id)
        # One older than a few intervals means nobody is probing it now.
        current = row is not None and now - row.checked_at <= timedelta(
            seconds=3 * row.interval_seconds + 60
        )
        status: Literal["up", "down", "not_checked"] = "not_checked"
        if row is not None and current:
            status = "up" if row.ok else "down"
        found.append(
            ProbeRead(
                id=target.component_id,
                name=target.name,
                kind=target.type,
                address=shown_address(target),
                status=status,
                checked_at=row.checked_at if row else None,
                response_ms=row.latency_ms if row and current else None,
                detail=row.detail if row and current else None,
                failures=row.failures if row and current else 0,
                failures_before_incident=failures_before,
                interval_seconds=target.interval_seconds,
                incident_id=incidents.get(probe_component(target.component_id)),
            )
        )
    return found
