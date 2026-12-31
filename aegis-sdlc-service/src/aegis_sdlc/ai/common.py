"""What the Planner, QA, Coder and Reviewer share: data blocks for the shared loop and how a loop result is read."""

from __future__ import annotations

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.loop import StageResult
from aegis_sdlc.ai.scaffold import ContextBlock
from aegis_sdlc.ai.untrusted import clean_text
from aegis_sdlc.ai.work_context import WorkContext
from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.pipeline import stage_audit as _audit
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.prompts import Prompt


class AgentGatewayError(Exception):
    """The model gateway failed; the stage errors and the orchestrator retries the attempt."""


def block(label: str, text: str, *, max_chars: int = 12_000) -> ContextBlock:
    """One untrusted data block: invisible characters removed, secrets redacted, our delimiter unforgeable, capped.

    The loop sends it as a labelled data message, which the Aegis gateway quotes and screens again.
    """
    return ContextBlock(label, clean_text(text)[:max_chars])


def work_item_task(ctx: StageContext) -> str:
    """The trusted references of the work item (ids the service itself set, never client text)."""
    item = ctx.work_item
    return (
        "Work item (service-set references):\n"
        f"- incident: {item.incident_id}\n- diagnosis: {item.diagnosis_id}\n- approved plan: {item.plan_id}\n"
        f"- repository: {item.repo_full_name} (base branch {item.base_branch}); round {ctx.round}"
    )


def work_item_blocks(ctx: StageContext, wc: WorkContext | None) -> list[ContextBlock]:
    """The data blocks about the work item: acceptance check, Aegis context, an answered question."""
    blocks = [block("approved-acceptance-check", ctx.work_item.acceptance_check, max_chars=4000)]
    if wc is not None:
        if wc.incident:
            blocks.append(block("incident", wc.incident))
        for index, text in enumerate(wc.evidence[:5], start=1):
            blocks.append(block(f"evidence-{index}", text, max_chars=4000))
        if wc.diagnosis:
            blocks.append(block("diagnosis", wc.diagnosis))
        if wc.approved_solution:
            blocks.append(block("approved-solution", wc.approved_solution))
    if ctx.question is not None and ctx.question.answer is not None:
        blocks.append(block("your-question", ctx.question.question, max_chars=2000))
        blocks.append(block("answer-from-a-person", ctx.question.answer, max_chars=4000))
    if ctx.guidance:
        blocks.append(block("supervisor-guidance", ctx.guidance, max_chars=4000))
    return blocks


async def log_prompt(factory: async_sessionmaker[AsyncSession], ctx: StageContext, prompt: Prompt) -> None:
    """Record which prompt version a stage run uses (the loop records the per-step rows)."""
    await _audit.record(
        factory,
        ctx,
        kind=StepKind.CHECK,
        decision="prompt",
        rationale=prompt.label,
        input={"prompt": prompt.label, "prompt_sha256": prompt.sha256},
    )


def check_gateway[F: BaseModel](result: StageResult[F]) -> StageResult[F]:
    """Pass a result through, raising when the model could not be reached at all.

    Raises:
        AgentGatewayError: The run ended with `llm_error` (the orchestrator retries the attempt).
    """
    if result.status == "llm_error":
        raise AgentGatewayError(result.reason[:200])
    return result
