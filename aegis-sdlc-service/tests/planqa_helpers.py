"""A scripted stand-in for the agent loop and a rig (database, fake sandbox, workspace tools) for the Planner and QA."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

import sqlalchemy as sa
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.loop import FinishCheck, StageResult, StopStatus
from aegis_sdlc.ai.runtime import AgentLimits
from aegis_sdlc.ai.scaffold import StagePrompts
from aegis_sdlc.ai.tools import ToolResult, ToolSpec
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StageRunStatus
from aegis_sdlc.models.tables import Repository, StageRun
from aegis_sdlc.pipeline.base import PreviousOutcome, QuestionSnapshot, StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import StageOutcome
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.harness import Harness
from tests.fakes.sandbox import FakeSandboxClient
from tests.fakes.stages import ScriptedStages

TREE = {
    "requirements.txt": "",
    "shop/total.py": "def compute_total(items):\n    return sum(i.price for i in items[:-1])\n",
    "shop/cart.py": "from shop.total import compute_total\n\ndef checkout(c):\n    return compute_total(c)\n",
    "tests/test_cart.py": "def test_cart():\n    assert True\n",
    ".github/workflows/ci.yml": "name: ci\n",
}


@dataclass
class LoopCall:
    """One run of the loop: what the stage handed over, and helpers a script uses to act like the model."""

    stage: Stage
    ctx: StageContext
    tools: dict[str, ToolSpec]
    prompts: StagePrompts
    schema: type[BaseModel]
    finish_check: FinishCheck[BaseModel] | None
    accepted: BaseModel | None = None
    feedback: list[str] = field(default_factory=list)
    stop: StopStatus = "max_steps"

    async def use(self, name: str, **args: object) -> ToolResult:
        """Call a tool as the loop would (arguments validated by the tool's model)."""
        spec = self.tools[name]
        return await spec.handler(spec.args.model_validate(args))

    async def finish(self, finish: BaseModel) -> str | None:
        """Finish; returns the service's rejection text, or None when the finish was accepted."""
        problem = await self.finish_check(finish) if self.finish_check else None
        if problem is not None:
            self.feedback.append(problem)
            return problem
        self.accepted = finish
        return None


type Script = Callable[[LoopCall], Awaitable[None]]


class ScriptedLoop:
    """A `StageLoop` that runs one script per call; a script that never finishes ends as `max_steps` (or its `stop`)."""

    def __init__(self, *scripts: Script) -> None:
        self._scripts = list(scripts)
        self.calls: list[LoopCall] = []

    async def run[F: BaseModel](
        self,
        stage: Stage,
        ctx: StageContext,
        tools: Sequence[ToolSpec],
        prompts: StagePrompts,
        schema: type[F],
        *,
        limits: AgentLimits | None = None,
        finish_check: FinishCheck[F] | None = None,
    ) -> StageResult[F]:
        call = LoopCall(
            stage,
            ctx,
            {t.name: t for t in tools},
            prompts,
            schema,
            finish_check,  # type: ignore[arg-type]
        )
        self.calls.append(call)
        await self._scripts.pop(0)(call)
        finish = call.accepted
        if finish is None:
            return StageResult(stage=stage, status=call.stop, reason=call.stop)
        assert isinstance(finish, schema)
        return StageResult(stage=stage, status="finished", reason="", finish=finish)


class RaisingTreeTools(WorkspaceTools):
    """Workspace tools whose listing fails, for the repo-map failure path."""

    async def tree(self, path: str = "", depth: int = 2):  # type: ignore[no-untyped-def]
        from aegis_sdlc.workspace.tools import WorkspaceToolError

        raise WorkspaceToolError("boom", "listing failed")


@dataclass
class Rig:
    factory: async_sessionmaker[AsyncSession]
    settings: Settings
    sandbox: FakeSandboxClient
    item_id: uuid.UUID
    stage_run_id: uuid.UUID

    def tools(self, _wid: uuid.UUID | None = None) -> WorkspaceTools:
        return WorkspaceTools(self.sandbox, self.item_id, RepoPolicy())

    def ctx(
        self,
        stage: Stage,
        *previous: StageOutcome,
        question: QuestionSnapshot | None = None,
        acceptance_check: str = "total must include the last item",
    ) -> StageContext:
        item = WorkItemSnapshot(
            id=self.item_id,
            client_id="aegis",
            incident_id="INC-1",
            diagnosis_id="DIAG-1",
            plan_id="PLAN-1",
            repo_full_name="acme/shop",
            base_branch="main",
            acceptance_check=acceptance_check,
            reproducible=None,
            branch_name=None,
            pr_number=None,
            pr_url=None,
        )
        return StageContext(
            stage=stage,
            stage_run_id=self.stage_run_id,
            attempt=1,
            round=1,
            work_item=item,
            previous_outcomes=tuple(PreviousOutcome(Stage.PLANNER, 1, o) for o in previous),
            question=question,
        )


async def make_rig(
    factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    sandbox: FakeSandboxClient,
    tree: dict[str, str] | None = None,
) -> Rig:
    """An accepted work item on a fixture repository with a seeded workspace and one stage-run row."""
    settings = settings.model_copy(update={"open_prs_per_repo_limit": 20, "sandbox_allow_fixtures": True})
    harness = Harness(factory, settings, ScriptedStages())
    item_id = await harness.accept()
    async with factory() as session, session.begin():
        await session.execute(sa.update(Repository).values(source="fixture:x", build_override=sa.null()))
        run = StageRun(
            work_item_id=item_id,
            stage="qa",
            round=1,
            status=StageRunStatus.RUNNING.value,
            dispatched_at=datetime.now(UTC),
        )
        session.add(run)
        await session.flush()
        run_id = run.id
    await sandbox.create_workspace(item_id)
    sandbox.seed(item_id, TREE if tree is None else tree)
    return Rig(factory, settings, sandbox, item_id, run_id)
