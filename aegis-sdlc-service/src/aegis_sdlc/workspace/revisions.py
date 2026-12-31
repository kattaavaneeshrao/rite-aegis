"""Revisions in PostgreSQL: one row per accepted proposal."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Revision, Workspace
from aegis_sdlc.workspace.models import FileChange, PolicyFinding, RevisionRecord

_files = TypeAdapter(list[FileChange])
_findings = TypeAdapter(list[PolicyFinding])


class DbRevisionStore:
    """Stores and lists one work item's revisions.

    Args:
        factory: Session factory (each call owns its transaction).
        work_item_id: The item the revisions belong to.
        round: The rework round new revisions are recorded in.
    """

    def __init__(
        self, factory: async_sessionmaker[AsyncSession], work_item_id: uuid.UUID, round: int
    ) -> None:
        self._factory = factory
        self._work_item_id = work_item_id
        self._round = round

    async def record(
        self, *, summary: str, files: list[FileChange], diff: str, findings: list[PolicyFinding]
    ) -> int:
        """Store an accepted proposal and return its number (1, 2, ... per work item)."""
        async with self._factory() as session, session.begin():
            # serialise numbering for the item; the workspace row exists once a workspace does
            await session.execute(
                sa.select(Workspace.work_item_id)
                .where(Workspace.work_item_id == self._work_item_id)
                .with_for_update()
            )
            last = await session.scalar(
                sa.select(sa.func.max(Revision.number)).where(Revision.work_item_id == self._work_item_id)
            )
            number = (last or 0) + 1
            session.add(
                Revision(
                    work_item_id=self._work_item_id,
                    round=self._round,
                    number=number,
                    summary=summary,
                    files=_json(_files.dump_python(files, mode="json")),
                    diff=diff,
                    findings=_json(_findings.dump_python(findings, mode="json")),
                    accepted=True,
                )
            )
        return number

    async def list_all(self) -> list[RevisionRecord]:
        """Every revision of the item, oldest first."""
        async with self._factory() as session:
            rows = await session.scalars(
                sa.select(Revision)
                .where(Revision.work_item_id == self._work_item_id)
                .order_by(Revision.number)
            )
            return [
                RevisionRecord(
                    number=row.number,
                    round=row.round,
                    summary=row.summary,
                    files=_files.validate_python(row.files),
                    findings=_findings.validate_python(row.findings),
                    accepted=row.accepted,
                    diff=row.diff,
                    created_at=row.created_at,
                )
                for row in rows
            ]


def _json(value: object) -> list[JsonValue]:
    assert isinstance(value, list)
    return value
