"""Who an email about an event goes to: the default list, then the people involved.

The people involved are the ones the event itself names, taken from what Aegis already stores:
the incident's owner (its contact address), an approval's requester, and the approver a code fix
message is for. An address counts when the people table knows it (an active person) or, for the
incident's own contact, when it is a valid address. Nobody is mailed twice.
"""

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.approval import Approval
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.person import Person
from app.notifications.message import ADDRESS, OVERSIGHT_SERIOUS, NoticeEvent

MAX_TO = 50


def _address(value: object) -> str | None:
    text = str(value or "").strip().lower()
    return text if ADDRESS.match(text) else None


def merge(*groups: Iterable[str]) -> list[str]:
    """The addresses of all groups, in order, each once (compared in lower case)."""
    seen: dict[str, None] = {}
    for group in groups:
        for address in group:
            seen.setdefault(address.strip().lower(), None)
    return list(seen)[:MAX_TO]


async def involved(session: AsyncSession, notice: NoticeEvent) -> list[str]:
    """The addresses of the people the event is about (may be none)."""
    from_people: list[str] = []
    contact: str | None = None
    if notice.incident_id:
        incident = await session.get(Incident, uuid.UUID(notice.incident_id))
        if incident is not None:
            contact = _address(incident.owner_contact)
            from_people += [incident.owner or ""]
    if notice.approval_id:
        approval = await session.get(Approval, uuid.UUID(notice.approval_id))
        if approval is not None:
            from_people += [approval.requested_by, approval.raised_by or ""]
    if notice.kind != OVERSIGHT_SERIOUS:
        event = await session.get(IncidentEvent, uuid.UUID(notice.event_id))
        data: dict[str, Any] = (event.data or {}) if event is not None else {}
        from_people.append(str(data.get("approver") or ""))
    wanted = {a for a in (_address(v) for v in from_people) if a}
    known: list[str] = []
    if wanted:
        rows = await session.scalars(
            select(Person.email).where(func.lower(Person.email).in_(wanted), Person.active)
        )
        known = sorted(email.lower() for email in rows)
    return merge(known, [contact] if contact else [])
