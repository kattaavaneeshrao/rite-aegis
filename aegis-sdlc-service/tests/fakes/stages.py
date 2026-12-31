"""Stage runners with scripted answers, for driving the orchestrator in tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field

from aegis_sdlc.core.domain import Stage
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import (
    ChangeReady,
    Clean,
    Deployed,
    NoBlockers,
    Passed,
    PlanReady,
    Published,
    Reproduced,
    StageOutcome,
    Verified,
)
from aegis_sdlc.pipeline.registry import LIFECYCLE, StageRegistry

type Step = StageOutcome | Exception
type Hook = Callable[[StageContext], Awaitable[None]]

PR_URL = "https://github.com/acme/shop/pull/7"

DEFAULTS: dict[Stage, StageOutcome] = {
    Stage.PRE_QA: Reproduced(
        cause="code",
        evidence="the checkout total drops the last item",
        steps=["ran the checkout with two items"],
        summary="the last item goes missing",
    ),
    Stage.PLANNER: PlanReady(plan="fix the total", reproducible=True),
    Stage.CODER: ChangeReady(summary="keep the last item", files=["shop/total.py"]),
    Stage.TESTER: Passed(summary="all green"),
    Stage.SCANNER: Clean(),
    Stage.REVIEWER: NoBlockers(findings=[]),
    Stage.DEPLOY_CHECKER: Deployed(head_sha="0123456789abcdef", evidence="CI is green on the merge commit"),
    Stage.POST_QA: Verified(evidence="the checkout total keeps the last item"),
}


@dataclass
class ScriptedStages:
    """Answers each run from `script`, keyed by `(stage, round)`, else with the stage's default.

    A script value is one outcome (answered every time), an exception (raised every time) or a
    list consumed one entry per run, after which the defaults apply. Every context is recorded.
    """

    script: Mapping[tuple[Stage, int], Step | list[Step]] = field(default_factory=dict)
    before_run: Hook | None = None
    contexts: list[StageContext] = field(default_factory=list)
    _consumed: dict[tuple[Stage, int], int] = field(default_factory=dict)

    def registry(self) -> StageRegistry:
        """A registry whose every stage of the lifecycle is answered by this script."""
        return StageRegistry({stage: _Runner(stage, self) for stage in LIFECYCLE})

    def runs_of(self, stage: Stage) -> list[StageContext]:
        """The recorded contexts of one stage, in order."""
        return [ctx for ctx in self.contexts if ctx.stage == stage]

    async def answer(self, ctx: StageContext) -> StageOutcome:
        self.contexts.append(ctx)
        if self.before_run is not None:
            await self.before_run(ctx)
        key = (ctx.stage, ctx.round)
        step = self._next(key)
        if isinstance(step, Exception):
            raise step
        return step if step is not None else self._default(ctx)

    def _next(self, key: tuple[Stage, int]) -> Step | None:
        entry = self.script.get(key)
        if isinstance(entry, list):
            index = self._consumed.get(key, 0)
            self._consumed[key] = index + 1
            return entry[index] if index < len(entry) else None
        return entry

    @staticmethod
    def _default(ctx: StageContext) -> StageOutcome:
        if ctx.stage == Stage.PUBLISHER:
            # the first publish opens the pull request; later ones update it
            return Published(
                branch="sdlc/inc-1", pr_number=7, pr_url=PR_URL, first=ctx.work_item.pr_number is None
            )
        return DEFAULTS[ctx.stage]


@dataclass
class _Runner:
    stage: Stage
    owner: ScriptedStages

    async def run(self, ctx: StageContext) -> StageOutcome:
        return await self.owner.answer(ctx)
