"""Diagnose's scope, worked out by code, no model (Aegis v2 B3): what an incident touches.

- `affected_boxes`: the incident's own box on the environment's saved System Map and the boxes
  linked to it (app.integrations.boxes.scope_boxes);
- `related_incidents`: the environment's other open incidents that share its component or entity,
  or sit on a linked box, and overlap it within the rule's grouping window;
- `suggested_merge`: the oldest related incident that shares the component or entity. A
  suggestion for people to read on the incident page; nothing is ever merged automatically.

The result is the `scope` of the solution record, as plain JSON.
"""

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.boxes import box_of, evidence_component, scope_boxes
from app.integrations.maps import latest
from app.models.incident import TERMINAL_STATES, Incident
from app.repositories.catalog_repo import CatalogRepository

DEFAULT_WINDOW_SECONDS = 900
MAX_RELATED = 10
CANDIDATES = 50


@dataclass(frozen=True)
class IncidentView:
    """What scope needs of an incident, so the pure part has no database in it."""

    id: uuid.UUID
    title: str
    status: str
    rule: str
    entity: str
    component: str | None
    first_seen: datetime
    last_seen: datetime


def view_of(incident: Incident) -> IncidentView:
    return IncidentView(
        id=incident.id,
        title=incident.title,
        status=incident.status,
        rule=incident.rule_id,
        entity=incident.entity,
        component=evidence_component(incident.diagnostic_pack),
        first_seen=incident.first_seen_at,
        last_seen=incident.last_seen_at,
    )


def build_scope(
    body: Mapping[str, Any] | None,
    incident: IncidentView,
    others: Sequence[IncidentView],
    *,
    window_seconds: int = DEFAULT_WINDOW_SECONDS,
) -> dict[str, Any]:
    """The scope as JSON: `affected_boxes`, `related_incidents`, `suggested_merge`."""
    body = body or {}
    boxes = scope_boxes(body, component=incident.component, rule=incident.rule)
    names = {b["box_id"]: b for b in boxes}
    window = timedelta(seconds=window_seconds)
    related: list[tuple[int, IncidentView, str]] = []
    for other in others:
        if other.id == incident.id:
            continue
        # Open together: each one started before the other went quiet, within the window.
        if other.first_seen > incident.last_seen + window or other.last_seen < (
            incident.first_seen - window
        ):
            continue
        reason, strength = _why(body, incident, other, names)
        if reason is not None:
            related.append((strength, other, reason))
    related.sort(key=lambda r: (-r[0], r[1].first_seen))
    related = related[:MAX_RELATED]
    merge = next(
        ((o, reason) for strength, o, reason in sorted(related, key=_oldest) if strength >= 2),
        None,
    )
    return {
        "affected_boxes": boxes,
        "related_incidents": [
            {
                "incident_id": str(o.id),
                "title": o.title,
                "status": o.status,
                "component": o.component,
                "reason": reason,
            }
            for _, o, reason in related
        ],
        "suggested_merge": (
            {
                "incident_id": str(merge[0].id),
                "reason": f"{_sentence(merge[1])}; they may be one problem, so a person may "
                "want to merge them",
            }
            if merge
            else None
        ),
    }


def _sentence(text: str) -> str:
    return text[:1].upper() + text[1:]


def _oldest(item: tuple[int, IncidentView, str]) -> datetime:
    return item[1].first_seen


def _why(
    body: Mapping[str, Any],
    incident: IncidentView,
    other: IncidentView,
    boxes: Mapping[str, Mapping[str, str]],
) -> tuple[str | None, int]:
    """Why `other` is related (None when it is not) and how strongly: 3 the same component and
    entity, 2 the same component or entity, 1 only a linked box."""
    same_component = incident.component is not None and other.component == incident.component
    same_entity = other.entity == incident.entity
    if same_component and same_entity:
        return f"same component ({other.component}) and same entity ({other.entity})", 3
    if same_component:
        return f"same component ({other.component})", 2
    if same_entity:
        return f"same entity ({other.entity})", 2
    box = box_of(body, component=other.component, rule=other.rule)
    if box is not None and str(box["id"]) in boxes:
        found = boxes[str(box["id"])]
        return f"on the linked box {found['name']} ({found['relation']})", 1
    return None, 0


async def compute_scope(session: AsyncSession, incident: Incident) -> dict[str, Any]:
    """The scope of `incident`, read from the saved map and the environment's open incidents."""
    version = await latest(session, incident.environment_id)
    rule = await CatalogRepository(session).get_rule(incident.product_id, incident.rule_id)
    window = rule.grouping_window_seconds if rule is not None else DEFAULT_WINDOW_SECONDS
    rows = await session.execute(
        select(Incident)
        .where(
            Incident.environment_id == incident.environment_id,
            Incident.id != incident.id,
            Incident.status.not_in(TERMINAL_STATES),
        )
        .order_by(Incident.last_seen_at.desc())
        .limit(CANDIDATES)
    )
    others = [view_of(row) for row in rows.scalars()]
    return build_scope(
        version.body if version is not None else None,
        view_of(incident),
        others,
        window_seconds=window,
    )
