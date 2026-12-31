"""Incident ledger endpoints: the audit ledger, the sub ledger and closure."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.api.auth import authenticated_client
from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.core.database import get_session
from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Client, StepLogRow, SubLedger, WorkItem
from aegis_sdlc.schemas.incidents import (
    AuditEntryResponse,
    AuditLedgerPage,
    ClosureRequest,
    SubLedgerResponse,
)
from aegis_sdlc.services import step_log

router = APIRouter(prefix="/v1", tags=["incidents"])

ClientDep = Annotated[Client, Depends(authenticated_client)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]


def _not_found() -> AppError:
    # the same answer for "no such incident" and "someone else's incident"
    return AppError(status_code=404, code="incident_not_found", message="Incident not found")


def _present(row: SubLedger) -> SubLedgerResponse:
    return SubLedgerResponse.model_validate(
        {
            "incident_key": row.incident_key,
            "status": row.status,
            "data": row.data,
            "updated_at": row.updated_at,
        }
    )


@router.get("/incidents/{incident_key}/audit-ledger", response_model=APIResponse[AuditLedgerPage])
async def get_audit_ledger(
    incident_key: str,
    client: ClientDep,
    session: SessionDep,
    cursor: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> APIResponse[AuditLedgerPage]:
    """Read the caller's audit-ledger entries for an incident, oldest first, after the cursor (a step id)."""
    rows = list(
        (
            await session.scalars(
                sa.select(StepLogRow)
                .outerjoin(WorkItem, WorkItem.id == StepLogRow.work_item_id)
                .where(
                    StepLogRow.incident_key == incident_key,
                    StepLogRow.id > cursor,
                    sa.or_(
                        WorkItem.client_id == client.id,
                        # service-level entries (closure) have no work item: the sub ledger names the owner
                        # (a closure names its client; one written before that did is the sub ledger owner's)
                        sa.and_(
                            StepLogRow.work_item_id.is_(None),
                            sa.or_(
                                StepLogRow.output["client_id"].as_string().is_(None),
                                StepLogRow.output["client_id"].as_string() == client.id,
                            ),
                            sa.exists().where(
                                SubLedger.incident_key == incident_key, SubLedger.client_id == client.id
                            ),
                        ),
                    ),
                )
                .order_by(StepLogRow.id)
                .limit(limit + 1)
            )
        ).all()
    )
    page = rows[:limit]
    next_cursor = page[-1].id if len(rows) > limit else None
    entries = [
        AuditEntryResponse(
            id=row.id,
            work_item_id=str(row.work_item_id) if row.work_item_id is not None else None,
            stage=row.stage,
            round=row.round,
            kind=StepKind(row.kind),
            input=row.input,
            rationale=row.rationale,
            decision=row.decision,
            output=row.output,
            at=row.at,
            prev_hash=row.prev_hash,
            hash=row.hash,
        )
        for row in page
    ]
    return APIResponse(success=True, data=AuditLedgerPage(entries=entries, next_cursor=next_cursor))


async def _sub_ledger_for(
    session: AsyncSession, client: Client, incident_key: str, *, lock: bool
) -> SubLedger:
    row = await session.get(SubLedger, (client.id, incident_key), with_for_update=lock)
    if row is None:
        raise _not_found()
    return row


@router.get("/incidents/{incident_key}/sub-ledger", response_model=APIResponse[SubLedgerResponse])
async def get_sub_ledger(
    incident_key: str, client: ClientDep, session: SessionDep
) -> APIResponse[SubLedgerResponse]:
    """Read the consolidated record of one of the caller's incidents."""
    return APIResponse(
        success=True, data=_present(await _sub_ledger_for(session, client, incident_key, lock=False))
    )


@router.post("/incidents/{incident_key}/closure", response_model=APIResponse[SubLedgerResponse])
async def close_incident(
    incident_key: str, payload: ClosureRequest, client: ClientDep, session: SessionDep
) -> APIResponse[SubLedgerResponse]:
    """Close an incident or reopen it: appends an audit entry and updates the sub ledger."""
    row = await _sub_ledger_for(session, client, incident_key, lock=True)
    now = datetime.now(UTC)
    closure: dict[str, JsonValue] = {
        "status": payload.status,
        "by": payload.by,
        "note": payload.note,
        "at": now.isoformat(),
    }
    await step_log.append(
        session,
        work_item_id=None,
        stage="incident",
        round=0,
        kind=StepKind.DECISION,
        input={"status": payload.status, "by": payload.by, "note": payload.note},
        rationale=payload.note or f"incident {payload.status} by {payload.by}",
        decision="incident_closure",
        output={"status": payload.status, "client_id": client.id},
        at=now,
        incident_key=incident_key,
    )
    row.data = {**row.data, "status": payload.status, "closure": closure}
    row.status = payload.status
    row.updated_at = now
    await session.commit()
    return APIResponse(success=True, data=_present(row))
