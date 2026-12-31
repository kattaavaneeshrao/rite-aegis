"""Each database box on an environment's saved System Map, with how it has been answering
(database monitoring): read by the System Health page and the commentary's facts."""

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.integrations import maps
from app.integrations.db_grants import sessions_note
from app.integrations.db_monitor import (
    DbThresholds,
    judge,
    ratio_of,
    response_ms,
    sessions_pct,
)
from app.integrations.deep_checks import SAMPLE_ENGINES
from app.models.product import Environment
from app.schemas.health import DatabaseRead, DatabaseSeriesPoint
from app.services.db_samples import latest_series, usual_by_component


def thresholds() -> DbThresholds:
    return DbThresholds(
        slow_factor=settings.db_slow_factor,
        slow_min_extra_ms=settings.db_slow_min_extra_ms,
        slow_probes=settings.db_slow_probes,
        pool_warn_pct=settings.db_pool_warn_pct,
    )


async def database_boxes(session: AsyncSession, environment: Environment) -> list[dict[str, Any]]:
    """The saved map's database boxes, in map order; none when no map is saved."""
    version = await maps.latest(session, environment.id)
    if version is None:
        return []
    return [c for c in version.body.get("components", []) if c.get("type") == "database"]


async def database_reads(
    session: AsyncSession, product: str, environment: Environment, now: datetime
) -> list[DatabaseRead]:
    boxes = await database_boxes(session, environment)
    if not boxes:
        return []
    ids = [str(b["id"]) for b in boxes]
    series = await latest_series(session, product, environment.key, ids)
    usual = await usual_by_component(session, now, product=product, environment=environment.key)
    t = thresholds()
    found: list[DatabaseRead] = []
    for box in boxes:
        cid = str(box["id"])
        values = box.get("values", {})
        engine = str(values.get("engine") or "")
        rows = series.get(cid, [])
        last = rows[-1] if rows else None
        usual_ms = usual.get((environment.key, cid))
        response = response_ms(last.connect_ms, last.query_ms) if last else None
        pct = sessions_pct(last.sessions_used, last.sessions_max) if last else None
        wired = engine in SAMPLE_ENGINES and bool(values.get("username"))
        # A box that answers with no timings has fallen back to its port check.
        deep = wired and (last is None or not last.ok or last.query_ms is not None)
        answered = next((r for r in reversed(rows) if r.ok), None)
        note = (
            sessions_note(engine)
            if deep and answered is not None and answered.sessions_used is None
            else None
        )
        found.append(
            DatabaseRead(
                id=cid,
                name=str(box.get("name") or cid),
                engine=engine,
                deep=deep,
                status=judge(
                    ok=None if last is None else last.ok,
                    response=response,
                    usual=usual_ms,
                    pct=pct,
                    t=t,
                ),
                last_at=last.at if last else None,
                connect_ms=last.connect_ms if last else None,
                query_ms=last.query_ms if last else None,
                response_ms=response,
                usual_ms=usual_ms,
                ratio=ratio_of(response, usual_ms),
                sessions_used=last.sessions_used if last else None,
                sessions_max=last.sessions_max if last else None,
                sessions_pct=pct,
                own_sessions=last.own_sessions if last else None,
                detail=last.detail if last else None,
                sessions_note=note,
                series=[
                    DatabaseSeriesPoint(
                        at=r.at,
                        response_ms=response_ms(r.connect_ms, r.query_ms),
                        sessions_pct=sessions_pct(r.sessions_used, r.sessions_max),
                        ok=r.ok,
                    )
                    for r in rows
                ],
            )
        )
    return found
