"""Post QA (POST_QA, `sdlc_post_qa`): verifies on the deployed app that the merged change fixed the problem.

Tools: `app_request` only, built read-only (GET and HEAD) whatever the app profile allows. Outcomes: `Verified`,
`NotVerified`, `NeedsInfo` (nothing can be checked safely, or the app has no profile: a person verifies) and `Failed`.
The orchestrator alone decides what happens next. The stage never writes to the workspace.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.pre_qa.stage import AppProfileSource, db_app_profile_source
from aegis_sdlc.ai.common import block, check_gateway, log_prompt
from aegis_sdlc.ai.loop import StageLoop
from aegis_sdlc.ai.plan_qa_schemas import Long
from aegis_sdlc.ai.runtime import limits_for
from aegis_sdlc.ai.scaffold import ContextBlock, StagePrompts
from aegis_sdlc.ai.tools import ToolSpec
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.integrations.app_address import app_client
from aegis_sdlc.integrations.app_http import app_request_tool
from aegis_sdlc.integrations.app_probe import probe_app
from aegis_sdlc.pipeline import stage_audit as _audit
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import (
    Deployed,
    Failed,
    NeedsInfo,
    NotVerified,
    PlanReady,
    Reproduced,
    StageOutcome,
    Verified,
)
from aegis_sdlc.prompts import load_prompt
from aegis_sdlc.workspace import policy

NEEDS_A_PERSON = (
    "Post QA cannot verify this change safely on the deployed app; a person must verify it in Aegis"
)


class PostQaFinish(BaseModel):
    """What Post QA ends with."""

    model_config = ConfigDict(extra="forbid")

    outcome: Literal["verified", "not_verified", "failed"]
    evidence: Long | None = None
    details: Long | None = None
    reason: Long | None = None
    notes: Long | None = None

    @model_validator(mode="after")
    def _complete(self) -> PostQaFinish:
        needed = {"verified": "evidence", "not_verified": "details", "failed": "reason"}[self.outcome]
        if not getattr(self, needed):
            raise ValueError(f"{self.outcome} needs {needed}")
        return self


class PostQaStage:
    """Verifies the deployed app for one work item.

    Args:
        loop: The shared agent loop, on the `sdlc_post_qa` agent.
        factory: Session factory, for the step log.
        settings: Budgets.
        app_profile: Gives the app profile of the item's repository (default: read from the database).
        http_factory: Builds the HTTP client used for the app under test (one per run, closed after it).
    """

    stage = Stage.POST_QA

    def __init__(
        self,
        loop: StageLoop,
        factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        app_profile: AppProfileSource | None = None,
        http_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._loop = loop
        self._factory = factory
        self._settings = settings
        self._app_profile = app_profile or db_app_profile_source(factory)
        self._http_factory = http_factory or (lambda: app_client(settings.app_network_list))

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Verify the change on the deployed app.

        Raises:
            AgentGatewayError: The model gateway failed.
            TimeoutError: The stage deadline passed (raised by the caller's `wait_for`).
        """
        reproduced = _latest(ctx, Reproduced)
        profile = await self._app_profile(ctx)
        checkable = reproduced is not None and any(
            c.read_only_checkable for c in reproduced.acceptance_criteria
        )
        if profile is None or reproduced is None or not checkable:
            why = "no app profile" if profile is None else "no read-only-checkable criterion"
            await self._decision(ctx, "needs a person", why)
            return NeedsInfo(question=NEEDS_A_PERSON)
        # Post QA reads only: the tool is built from a profile without writes, whatever the app allows
        read_only = replace(profile, write_allowed=False)
        prompt = load_prompt("post_qa", "v1")
        await log_prompt(self._factory, ctx, prompt)
        http = self._http_factory()
        try:
            # the app must be up before its checks mean anything (it may have been the problem itself)
            probe = await probe_app(read_only, http)
            if not probe.up:
                details = policy.redact(f"the deployed app is not answering: {probe.detail}")[:2000]
                await self._decision(ctx, "not verified: the app is down", details)
                return NotVerified(details=details)
            specs: list[ToolSpec] = [app_request_tool(read_only, http)]
            prompts = StagePrompts(
                system=prompt.text,
                task="Verify on the deployed app that the problem is fixed, with GET and HEAD requests only, "
                "and finish. The app answers (checked just now); verify every read-only-checkable criterion, "
                "including that it answers its health check.",
                context=_blocks(ctx, reproduced),
                finish_help="Fill the fields of the outcome you choose.",
            )
            result = check_gateway(
                await self._loop.run(
                    Stage.POST_QA,
                    ctx,
                    specs,
                    prompts,
                    PostQaFinish,
                    limits=limits_for(
                        self._settings,
                        max_steps=self._settings.planner_max_steps,
                        max_seconds=self._settings.planner_max_seconds,
                        max_tokens=self._settings.planner_max_tokens,
                    ),
                )
            )
        finally:
            await http.aclose()
        if result.finish is None:
            if result.status in ("max_steps", "max_seconds", "max_tokens"):
                return Failed(reason="post_qa_budget_exhausted")
            return Failed(reason=f"post_qa_{result.status}")
        finish = result.finish
        if finish.outcome == "failed":
            return Failed(reason=policy.redact(finish.reason or "failed")[:500])
        if finish.outcome == "not_verified":
            details = policy.redact(finish.details or "")[:2000]
            await self._decision(ctx, "not verified", details)
            return NotVerified(details=details)
        evidence = policy.redact(finish.evidence or "")[:4000]
        await self._decision(ctx, "verified", evidence)
        return Verified(evidence=evidence)

    async def _decision(self, ctx: StageContext, decision: str, rationale: str) -> None:
        await _audit.record(
            self._factory, ctx, kind=StepKind.DECISION, decision=decision, rationale=rationale[:500]
        )


def _latest[T: StageOutcome](ctx: StageContext, kind: type[T]) -> T | None:
    found = [p.outcome for p in ctx.previous_outcomes if isinstance(p.outcome, kind)]
    return found[-1] if found else None


def _blocks(ctx: StageContext, reproduced: Reproduced) -> list[ContextBlock]:
    criteria = "\n".join(
        f"- [{'read-only checkable' if c.read_only_checkable else 'not read-only checkable: skip'}] {c.text}"
        for c in reproduced.acceptance_criteria
    )
    steps = "\n".join(f"{n}. {s}" for n, s in enumerate(reproduced.steps, 1))
    blocks = [
        block("acceptance-criteria", criteria, max_chars=4000),
        block("reproduction-steps", steps or "(none recorded)", max_chars=3000),
        block("error-signature", reproduced.error_signature or "(none recorded)", max_chars=700),
    ]
    deployed = _latest(ctx, Deployed)
    if deployed is not None:
        blocks.append(block("deployed-commit", deployed.head_sha, max_chars=100))
    plan = _latest(ctx, PlanReady)
    if plan is not None:
        blocks.append(block("plan-summary", plan.plan, max_chars=4000))
    if ctx.work_item.pr_url:
        blocks.append(block("pull-request", ctx.work_item.pr_url, max_chars=500))
    return blocks
