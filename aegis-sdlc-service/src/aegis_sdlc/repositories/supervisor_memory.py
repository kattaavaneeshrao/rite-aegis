"""The Supervisor's memory across work items: lessons per repository and per incident.

A lesson is text a model wrote, read by the Supervisor on later work items: it could carry text meant to steer it. So a
lesson is kept only from a work item that ended resolved, as one plain line of at most `MAX_CHARS` characters, without
the data markers the prompts use; it is shown to the Supervisor as data labelled as an AI's note; and people can list
and delete lessons (`aegis-sdlc lessons`).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.models.tables import SupervisorLesson

REPOSITORY = "repository"
INCIDENT = "incident"
MAX_CHARS = 300
_MARKERS = re.compile(r"<<<\s*(DATA|END)\b[^\n]*", re.IGNORECASE)


def clean(lesson: str) -> str:
    """One plain line: the prompts' data markers removed, whitespace collapsed, at most `MAX_CHARS` characters."""
    text = _MARKERS.sub(" ", lesson)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(text.split())[:MAX_CHARS]


@dataclass(frozen=True)
class Lesson:
    """A kept lesson, as people list it."""

    id: int
    scope: str
    key: str
    lesson: str
    work_item_id: uuid.UUID | None
    created_at: datetime


async def keep(
    session: AsyncSession,
    *,
    repository: str,
    incident: str,
    lesson: str,
    work_item_id: uuid.UUID,
    now: datetime,
) -> None:
    """Keep one lesson (cleaned) for the repository and for the incident (in the caller's transaction)."""
    text = clean(lesson)
    if not text:
        return
    for scope, key in ((REPOSITORY, repository), (INCIDENT, incident)):
        session.add(
            SupervisorLesson(scope=scope, key=key, lesson=text, work_item_id=work_item_id, created_at=now)
        )
    await session.flush()


async def recent(session: AsyncSession, scope: str, key: str, *, limit: int = 5) -> list[str]:
    """The newest lessons for a repository or an incident, newest first."""
    rows = await session.scalars(
        sa.select(SupervisorLesson.lesson)
        .where(SupervisorLesson.scope == scope, SupervisorLesson.key == key)
        .order_by(SupervisorLesson.id.desc())
        .limit(limit)
    )
    return list(rows.all())


async def listed(
    session: AsyncSession, *, scope: str | None = None, key: str | None = None, limit: int = 100
) -> list[Lesson]:
    """Kept lessons, newest first, for people to read (optionally of one repository or incident)."""
    query = sa.select(SupervisorLesson).order_by(SupervisorLesson.id.desc()).limit(limit)
    if scope is not None:
        query = query.where(SupervisorLesson.scope == scope)
    if key is not None:
        query = query.where(SupervisorLesson.key == key)
    rows = (await session.scalars(query)).all()
    return [Lesson(r.id, r.scope, r.key, r.lesson, r.work_item_id, r.created_at) for r in rows]


async def delete(session: AsyncSession, lesson_id: int) -> bool:
    """Delete one kept lesson; False when there is none with this id."""
    result = await session.execute(sa.delete(SupervisorLesson).where(SupervisorLesson.id == lesson_id))
    return bool(getattr(result, "rowcount", 0))
