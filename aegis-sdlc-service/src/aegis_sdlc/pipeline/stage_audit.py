"""Stage-level step-log rows (the loop writes the per-turn rows): redacted, capped, hash-chained."""

from __future__ import annotations

from collections.abc import Mapping

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.services import step_log
from aegis_sdlc.workspace import policy

_TEXT_CHARS = 2000
_ITEMS = 50


def clean(value: JsonValue) -> JsonValue:
    """Redact every string and cap sizes, so nothing secret or huge is stored."""
    if isinstance(value, str):
        return policy.redact(value)[:_TEXT_CHARS]
    if isinstance(value, list):
        return [clean(v) for v in value[:_ITEMS]]
    if isinstance(value, dict):
        return {str(k)[:100]: clean(v) for k, v in list(value.items())[:_ITEMS]}
    return value


async def record(
    factory: async_sessionmaker[AsyncSession],
    ctx: StageContext,
    *,
    kind: StepKind,
    decision: str,
    rationale: str,
    input: Mapping[str, JsonValue] | None = None,
    output: Mapping[str, JsonValue] | None = None,
) -> None:
    """Append one row for this stage run in its own transaction."""
    async with factory() as session, session.begin():
        await step_log.append(
            session,
            work_item_id=ctx.work_item.id,
            stage=ctx.stage.value,
            round=ctx.round,
            kind=kind,
            input=_dict(clean(dict(input or {}))),
            rationale=policy.redact(rationale)[:_TEXT_CHARS],
            decision=decision,
            output=_dict(clean(dict(output or {}))),
        )


def _dict(value: JsonValue) -> dict[str, JsonValue]:
    return value if isinstance(value, dict) else {}
