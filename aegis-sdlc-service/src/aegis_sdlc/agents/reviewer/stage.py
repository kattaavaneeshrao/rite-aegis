"""The reviewer stage: an independent review of the diff against the plan, tests and scan results.

The reviewer runs on the shared agent loop (agent `sdlc_reviewer`) in a fresh conversation of its own: it sees
the redacted diff, the plan, the acceptance check, the test summary and the scanner notes, and never the Coder's
reasoning or summary. Its tools are the shared read-only ones (list_files, view, search). The model must not be
the Coder's (checked from the step log). The worker re-checks every finding and decides `blockers` or
`no_blockers` itself.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.reviewer import prompts
from aegis_sdlc.agents.reviewer.audit import record_step
from aegis_sdlc.agents.reviewer.gate import BLOCKING, gate
from aegis_sdlc.agents.reviewer.models import REVIEWER_AGENT, FinishAction, ReviewVerdict
from aegis_sdlc.agents.reviewer.result import assemble_result
from aegis_sdlc.ai.common import check_gateway
from aegis_sdlc.ai.loop import StageLoop
from aegis_sdlc.ai.runtime import limits_for
from aegis_sdlc.ai.scaffold import ContextBlock, StagePrompts
from aegis_sdlc.ai.tools import workspace_toolbox
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import (
    Blockers,
    Clean,
    Finding,
    NoBlockers,
    PlanReady,
    Reproduced,
    StageOutcome,
    TestWritten,
)
from aegis_sdlc.repositories import step_log as step_log_repo
from aegis_sdlc.repositories import test_runs as runs_repo
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.tools import WorkspaceTools

type ToolsFactory = Callable[[uuid.UUID], WorkspaceTools]


_CONTEXT_CHARS = 240_000
"""The review reads the whole diff, so its data blocks get more room than a planning run's."""


class ReviewerNotIndependent(Exception):
    """The reviewer ran on the same model as the Coder, which the review rule forbids."""


class ReviewIncomplete(Exception):
    """The reviewer ran out of steps, tokens or time without a valid `finish` (a stage error, not a verdict)."""


def _latest[T](ctx: StageContext, kind: type[T]) -> T | None:
    found = [p.outcome for p in ctx.previous_outcomes if isinstance(p.outcome, kind)]
    return found[-1] if found else None


class ReviewerStage:
    """Reviews the change and returns `no_blockers` (with advisory notes and the result) or `blockers`.

    Args:
        loop: The shared agent loop (`agents.loop`); the review is a fresh run on the `sdlc_reviewer` agent.
        factory: Session factory.
        tools_factory: Builds the workspace tools of a work item (read-only use here).
        settings: Step, token and confidence limits.
    """

    stage = Stage.REVIEWER

    def __init__(
        self,
        loop: StageLoop,
        factory: async_sessionmaker[AsyncSession],
        tools_factory: ToolsFactory,
        settings: Settings,
    ) -> None:
        self._loop = loop
        self._factory = factory
        self._tools_factory = tools_factory
        self._settings = settings

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Run the review.

        Raises:
            ReviewerNotIndependent: Reviewer and Coder are linked to the same model.
            ReviewIncomplete: The reviewer did not finish within its caps.
            AgentGatewayError: The model gateway failed.
        """
        item = ctx.work_item
        tools = self._tools_factory(item.id)
        async with self._factory() as session:
            coder_models = await step_log_repo.models_of(session, item.id, Stage.CODER.value)
        if not coder_models:
            # fail closed: without the Coder's model there is no way to show the review is independent
            raise ReviewerNotIndependent(
                "the Coder's model is not in the step log, so independence cannot be shown"
            )
        diff = await tools.diff()
        scan = _latest(ctx, Clean)
        scan_findings = scan.findings if scan is not None else []
        if not diff.strip():
            empty = Finding(
                source="review", severity="blocker", message="the work tree has no change to review"
            )
            return Blockers(findings=[empty])

        plan = _latest(ctx, PlanReady)
        written = _latest(ctx, TestWritten)
        reproduced = written is not None and item.reproducible is not False
        plan_text = plan.plan if plan is not None else "(no plan text)"
        pre_qa = _latest(ctx, Reproduced)
        criteria = prompts.criteria_of(
            item.acceptance_check,
            plan_text,
            [c.text for c in pre_qa.acceptance_criteria] if pre_qa is not None else [],
        )
        blocks: list[ContextBlock] = []
        flagged = False
        for label, text in (
            ("plan", plan_text),
            ("acceptance-check", item.acceptance_check),
            ("acceptance-criteria", "\n".join(f"{n}. {c}" for n, c in enumerate(criteria, 1))),
            ("test-results", await self._test_summary(ctx)),
            (
                "scanner-notes",
                "\n".join(f"[{f.severity}] {f.source} {f.path}:{f.line} {f.message}" for f in scan_findings)
                or "none",
            ),
            ("diff", diff),
        ):
            clean, suspicious = prompts.screen(policy.redact(text))
            blocks.append(ContextBlock(label, clean))
            flagged = flagged or suspicious

        await record_step(
            self._factory,
            ctx,
            kind=StepKind.CHECK,
            decision="review_started",
            rationale="fresh context: diff, plan, tests and scanner notes only",
            input={
                "prompt_version": prompts.REVIEWER_PROMPT_VERSION,
                "diff_chars": len(diff),
                "criteria": len(criteria),
                "injection_suspected": flagged,
                "coder_models": ", ".join(sorted(coder_models)),
            },
            output={"agent": REVIEWER_AGENT},
        )
        stage_prompts = StagePrompts(
            system=prompts.REVIEWER_SYSTEM,
            task=prompts.review_task(reproduced=reproduced),
            context=blocks,
            finish_help="The review: decision, summary, findings (may be empty) and a status for each criterion.",
        )
        run = check_gateway(
            await self._loop.run(
                Stage.REVIEWER,
                ctx,
                workspace_toolbox(tools, scope=None, window=self._settings.agent_window_lines),
                stage_prompts,
                FinishAction,
                limits=limits_for(
                    self._settings,
                    max_steps=self._settings.reviewer_max_turns,
                    max_tokens=self._settings.reviewer_max_tokens,
                    context_chars=_CONTEXT_CHARS,
                ),
            )
        )
        if run.finish is None:
            raise ReviewIncomplete(f"no finish: {run.reason}")
        review = run.finish
        # the gateway reports the model that answered: it must be known and none of the ones that wrote the change
        if not run.model or run.model in coder_models:
            raise ReviewerNotIndependent(run.model or "the reviewer's model is unknown")
        blockers, advisories, decision, dropped, demoted = gate(
            review,
            diff,
            expected_criteria=criteria,
            min_confidence=self._settings.reviewer_min_confidence,
        )
        if flagged:
            advisories.append(
                Finding(
                    source="review",
                    severity="minor",
                    message="the repository text contains wording aimed at steering a reviewer",
                )
            )
        verdict = ReviewVerdict(
            decision=decision,
            model_decision=review.decision,
            summary=policy.redact(review.summary),
            model=run.model,
            prompt_version=prompts.REVIEWER_PROMPT_VERSION,
            blockers=blockers,
            advisories=advisories,
            criteria=review.criteria,
            dropped=dropped,
            demoted=demoted,
        )
        await record_step(
            self._factory,
            ctx,
            kind=StepKind.DECISION,
            decision=decision,
            rationale=f"{len(blockers)} blocker(s), {len(advisories)} advisory note(s); "
            f"model said {review.decision}; {dropped} dropped, {demoted} demoted by the gate",
            input={"steps": run.steps, "tokens": run.input_tokens + run.output_tokens},
            output={"blockers": len(blockers), "advisories": len(advisories)},
        )
        if blockers:
            return Blockers(findings=[*blockers, *advisories])
        notes = [*advisories, *(f for f in scan_findings if f.severity not in BLOCKING)]
        result = await assemble_result(
            self._factory,
            work_item_id=item.id,
            round=ctx.round,
            diff=diff,
            verdict=verdict,
            findings=notes,
            reproduction_tests=list(written.test_files) if written else [],
            scan={"findings": len(scan_findings)},
        )
        return NoBlockers(findings=notes, result=result.as_json())

    async def _test_summary(self, ctx: StageContext) -> str:
        async with self._factory() as session:
            work = await runs_repo.latest_of_side(session, ctx.work_item.id, "work")
            base = await runs_repo.latest_of_side(session, ctx.work_item.id, "base")
        return "\n".join(
            f"{name}: {json.dumps(run.summary, sort_keys=True) if run else 'no run'}"
            for name, run in (("base (before the change)", base), ("work (with the change)", work))
        )
