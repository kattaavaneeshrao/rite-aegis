"""Writing the review and scan steps to the hash-chained step log."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.services import step_log
from aegis_sdlc.workspace import policy


async def record_step(
    factory: async_sessionmaker[AsyncSession],
    ctx: StageContext,
    *,
    kind: StepKind,
    decision: str,
    rationale: str,
    input: dict[str, JsonValue],
    output: dict[str, JsonValue],
) -> None:
    """Append one step of the running stage in its own transaction.

    Text that may carry repository content is redacted by the caller; the rationale is redacted again here
    because it often quotes a model reply.
    """
    async with factory() as session, session.begin():
        await step_log.append(
            session,
            work_item_id=ctx.work_item.id,
            stage=ctx.stage.value,
            round=ctx.round,
            kind=kind,
            input=input,
            rationale=policy.redact(rationale)[:2000],
            decision=decision,
            output=output,
        )
