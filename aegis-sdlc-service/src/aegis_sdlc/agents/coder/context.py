"""What the Coder is told: the plan, the failing test, last round's feedback, all as data blocks for the shared loop."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.coder.prompts import task_prompt
from aegis_sdlc.ai.common import block
from aegis_sdlc.ai.scaffold import ContextBlock
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import PlanReady, TestWritten
from aegis_sdlc.repositories import test_runs as runs_repo
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import RevisionRecord

_PATH_TOKEN = re.compile(r"[\w./-]+\.(?:py|js|jsx|mjs|cjs|ts|tsx|java|go)\b")


@dataclass(frozen=True)
class Brief:
    """What the run starts from: the trusted task text, the data blocks, the paths the plan allows and the test
    files QA left in the work tree."""

    task: str
    blocks: list[ContextBlock]
    allowed_paths: tuple[str, ...]
    test_files: tuple[str, ...]


def _clean_paths(names: list[str]) -> tuple[str, ...]:
    cleaned: list[str] = []
    for name in names:
        try:
            normal = policy.normalize_path(name)
        except policy.PathError:
            continue
        if normal and normal not in cleaned:
            cleaned.append(normal)
    return tuple(cleaned)


def planned_files(plan: PlanReady | None) -> tuple[str, ...]:
    """The Coder's edit allow-list: the Planner's `affected_files` (vetted by the Planner stage).

    Only a plan without that list (an outcome stored before the field existed) falls back to guessing from the
    plan text: its `affected_files` if the text is JSON, else every path-like token.
    """
    if plan is None:
        return ()
    if plan.affected_files:
        return _clean_paths(list(plan.affected_files))
    names: list[str] = []
    start, end = plan.plan.find("{"), plan.plan.rfind("}")
    if 0 <= start < end:
        try:
            data = json.loads(plan.plan[start : end + 1])
        except ValueError:
            data = None
        listed = data.get("affected_files") if isinstance(data, dict) else None
        if isinstance(listed, list):
            names = [x for x in listed if isinstance(x, str)]
    if not names:
        names = _PATH_TOKEN.findall(plan.plan)
    return _clean_paths(names)


def _feedback(rework: dict[str, JsonValue] | None) -> str:
    if not rework:
        return ""
    cause = rework.get("cause")
    details = json.dumps(rework.get("details"), indent=1, ensure_ascii=False, default=str)
    return f"cause: {cause}\n{details}"


def qa_test_files(ctx: StageContext) -> tuple[str, ...]:
    """The test files QA wrote (from its `TestWritten` outcome): they stay in the work tree for every Coder run."""
    written = [p.outcome for p in ctx.previous_outcomes if isinstance(p.outcome, TestWritten)]
    return tuple(written[-1].test_files) if written else ()


async def build_brief(
    ctx: StageContext,
    factory: async_sessionmaker[AsyncSession],
    previous: RevisionRecord | None,
) -> Brief:
    """Assemble the task and the data blocks for this run.

    Args:
        ctx: The stage context (plan and QA outcomes, rework feedback, work item).
        factory: Session factory, to read the latest test output.
        previous: The accepted revision of the previous round, if any (the diff to improve on).
    """
    plan = next(
        (p.outcome for p in reversed(ctx.previous_outcomes) if isinstance(p.outcome, PlanReady)), None
    )
    tests = qa_test_files(ctx)
    blocks: list[ContextBlock] = []

    def add(label: str, body: str) -> None:
        if body.strip():
            blocks.append(block(label, body, max_chars=8000))

    add("approved-acceptance-check", ctx.work_item.acceptance_check[:500])
    add("plan", plan.plan if plan else "")
    if tests:
        add("qa-test-files", "\n".join(tests))
    add("latest-test-output", await _latest_output(factory, ctx.work_item.id))
    add("previous-round-feedback", _feedback(ctx.rework))
    if previous is not None:
        add(
            "previous-round-diff",
            previous.diff,
        )
    allowed = planned_files(plan)
    notes = []
    if tests:
        notes.append(
            "The failing test QA wrote (qa-test-files) is already in the work tree and stays; do not edit it."
        )
    if previous is not None:
        notes.append(
            "previous-round-diff is your change from the last round; it is not applied now: repeat what is right, "
            "fix what is wrong. previous-round-feedback says what to fix."
        )
    if allowed:
        notes.append("You may edit only these files (plus new files next to them): " + ", ".join(allowed))
    if not tests:
        notes.append(
            "No failing test exists for this item (the problem was not reproducible); follow the plan."
        )
    task = task_prompt(
        round=str(ctx.round),
        repo=ctx.work_item.repo_full_name,
        branch=ctx.work_item.base_branch,
        allowed="\n".join(notes),
    )
    return Brief(task=task, blocks=blocks, allowed_paths=allowed, test_files=tests)


async def _latest_output(factory: async_sessionmaker[AsyncSession], work_item_id: uuid.UUID) -> str:
    async with factory() as session:
        for side in ("work", "base"):
            run = await runs_repo.latest_run(session, work_item_id, side)
            if run is not None and run.output_tail:
                return run.output_tail
    return ""
