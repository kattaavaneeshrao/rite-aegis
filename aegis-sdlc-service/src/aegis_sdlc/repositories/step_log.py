"""Step-log queries (the chain itself is written by `audit.step_log`)."""

from __future__ import annotations

import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import StepLogRow


async def list_for_work_item(
    session: AsyncSession, work_item_id: uuid.UUID, *, after: int, limit: int
) -> list[StepLogRow]:
    """Return the item's entries after row id `after`, oldest first."""
    rows = await session.scalars(
        sa.select(StepLogRow)
        .where(StepLogRow.work_item_id == work_item_id, StepLogRow.id > after)
        .order_by(StepLogRow.id)
        .limit(limit)
    )
    return list(rows.all())


async def digest_for_work_item(session: AsyncSession, work_item_id: uuid.UUID) -> dict[str, JsonValue]:
    """A compact account of the item's step log: counts, the id range and the hash of the newest entry.

    Whoever holds the full log (`GET .../steps`) can check that it ends at `head_hash`, and `verify_chain`
    proves the log was not rewritten.
    """
    rows = (
        await session.execute(
            sa.select(StepLogRow.stage, sa.func.count())
            .where(StepLogRow.work_item_id == work_item_id)
            .group_by(StepLogRow.stage)
        )
    ).all()
    first, last = (
        await session.execute(
            sa.select(sa.func.min(StepLogRow.id), sa.func.max(StepLogRow.id)).where(
                StepLogRow.work_item_id == work_item_id
            )
        )
    ).one()
    head = (
        await session.scalar(sa.select(StepLogRow.hash).where(StepLogRow.id == last))
        if last is not None
        else None
    )
    by_stage: dict[str, JsonValue] = dict(rows)
    return {
        "entries": sum(count for _, count in rows),
        "first_id": first,
        "last_id": last,
        "head_hash": head,
        "by_stage": by_stage,
    }


async def last_model_of(session: AsyncSession, work_item_id: uuid.UUID, stage: str) -> str | None:
    """The model alias that answered the newest model call of `stage` for the item, or None.

    The shared loop writes `model` into the output of every model-call row; the reviewer uses this to refuse to
    review on the model that wrote the change.
    """
    rows = await session.scalars(
        sa.select(StepLogRow.output)
        .where(
            StepLogRow.work_item_id == work_item_id,
            StepLogRow.stage == stage,
            StepLogRow.kind == "model_call",
            StepLogRow.decision == "reply",
        )
        .order_by(StepLogRow.id.desc())
        .limit(5)
    )
    for output in rows:
        model = output.get("model")
        if isinstance(model, str) and model:
            return model
    return None


async def models_of(session: AsyncSession, work_item_id: uuid.UUID, stage: str) -> set[str]:
    """Every model alias that answered a model call of `stage` for the item, in any round.

    The reviewer must differ from all of them: a Coder that switched model between rounds still wrote part of the change
    on each one.
    """
    rows = await session.scalars(
        sa.select(StepLogRow.output).where(
            StepLogRow.work_item_id == work_item_id,
            StepLogRow.stage == stage,
            StepLogRow.kind == "model_call",
            StepLogRow.decision == "reply",
        )
    )
    return {model for output in rows if isinstance(model := output.get("model"), str) and model}
