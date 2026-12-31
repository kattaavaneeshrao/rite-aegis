"""Plain-JSON views of work items for the console (no API envelope)."""

from __future__ import annotations

import uuid
from typing import Any

import sqlalchemy as sa
from fastapi.encoders import jsonable_encoder
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.models.tables import Question, StageRun, StepLogRow, SubLedger, WorkItem, WorkItemEvent

_HIDDEN = frozenset({"request_hash", "idempotency_key"})
_LIST_FIELDS = (
    "id",
    "incident_id",
    "repo_full_name",
    "status",
    "next_status",
    "round",
    "reason",
    "pr_number",
    "pr_url",
    "created_at",
    "updated_at",
)

Json = dict[str, Any]


def _plain(value: Any) -> Any:
    return jsonable_encoder(value)


def _stage_of(item: WorkItem, runs: dict[uuid.UUID, str]) -> str | None:
    return runs.get(item.current_stage_run_id) if item.current_stage_run_id is not None else None


async def _stages(session: AsyncSession, ids: set[uuid.UUID]) -> dict[uuid.UUID, str]:
    if not ids:
        return {}
    rows = await session.execute(sa.select(StageRun.id, StageRun.stage).where(StageRun.id.in_(ids)))
    return {row.id: row.stage for row in rows}


async def list_items(session: AsyncSession, limit: int) -> list[Json]:
    """The newest items first, with the stage each is in."""
    items = list(
        (
            await session.scalars(
                sa.select(WorkItem).order_by(WorkItem.created_at.desc(), WorkItem.id).limit(limit)
            )
        ).all()
    )
    stages = await _stages(session, {i.current_stage_run_id for i in items if i.current_stage_run_id})
    out: list[Json] = []
    for item in items:
        row: Json = {name: _plain(getattr(item, name)) for name in _LIST_FIELDS}
        row["current_stage"] = _stage_of(item, stages)
        out.append(row)
    return out


async def item_json(session: AsyncSession, item: WorkItem) -> Json:
    """Every column of the item but the idempotency data, plus `current_stage`."""
    stages = await _stages(session, {item.current_stage_run_id} if item.current_stage_run_id else set())
    data: Json = {
        column.key: _plain(getattr(item, column.key))
        for column in sa.inspect(WorkItem).columns
        if column.key not in _HIDDEN
    }
    data["current_stage"] = _stage_of(item, stages)
    return data


async def stage_runs_json(session: AsyncSession, item_id: uuid.UUID) -> list[Json]:
    """The item's stage runs, oldest first."""
    rows = await session.scalars(
        sa.select(StageRun)
        .where(StageRun.work_item_id == item_id)
        .order_by(StageRun.dispatched_at, StageRun.id)
    )
    return [
        {
            "id": _plain(r.id),
            "stage": r.stage,
            "round": r.round,
            "attempt": r.attempt,
            "status": r.status,
            "dispatched_at": _plain(r.dispatched_at),
            "started_at": _plain(r.started_at),
            "finished_at": _plain(r.finished_at),
            "result": _plain(r.result),
        }
        for r in rows
    ]


async def questions_json(session: AsyncSession, item_id: uuid.UUID) -> list[Json]:
    """Every question asked for the item, oldest first."""
    rows = await session.scalars(
        sa.select(Question).where(Question.work_item_id == item_id).order_by(Question.asked_at, Question.id)
    )
    return [
        {
            "id": _plain(q.id),
            "stage": q.stage,
            "round": q.round,
            "question": q.question,
            "asked_at": _plain(q.asked_at),
            "answered_at": _plain(q.answered_at),
            "answer": q.answer,
            "answered_by": q.answered_by,
        }
        for q in rows
    ]


async def events_json(session: AsyncSession, item_id: uuid.UUID) -> list[Json]:
    """The item's outbox events, oldest first, without the bulky `step` ones."""
    rows = await session.scalars(
        sa.select(WorkItemEvent)
        .where(WorkItemEvent.work_item_id == item_id, WorkItemEvent.type != "step")
        .order_by(WorkItemEvent.occurred_at, WorkItemEvent.event_id)
    )
    return [
        {"id": e.event_id, "type": e.type, "created_at": _plain(e.occurred_at), "data": _plain(e.payload)}
        for e in rows
    ]


async def item_state(session: AsyncSession, item: WorkItem) -> Json:
    """What the `item` stream event carries."""
    return {
        "item": await item_json(session, item),
        "stage_runs": await stage_runs_json(session, item.id),
        "questions": await questions_json(session, item.id),
    }


async def item_detail(session: AsyncSession, item: WorkItem) -> Json:
    """The full detail view."""
    state = await item_state(session, item)
    ledger = await session.get(SubLedger, (item.client_id, item.incident_id))
    state["events"] = await events_json(session, item.id)
    state["sub_ledger"] = _plain(ledger.data) if ledger is not None else None
    return state


def step_json(row: StepLogRow) -> Json:
    """One step-log row."""
    return {
        "id": row.id,
        "stage": row.stage,
        "round": row.round,
        "kind": row.kind,
        "input": _plain(row.input),
        "rationale": row.rationale,
        "decision": row.decision,
        "output": _plain(row.output),
        "at": _plain(row.at),
    }
