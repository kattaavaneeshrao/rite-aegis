"""Pre QA (PRE_QA, `sdlc_pre_qa`): reproduces the reported problem on the deployed app and says whose fault it is.

Tools: the repository read-only tools, `app_request` (only when the repository has an app URL; reads only unless the
profile allows writes) and `kb_search` (the knowledge base, optional). Outcomes: `Reproduced` (cause `code` or
`environment`, with steps, evidence, error signature and acceptance criteria), `NotReproduced`, `Failed`. The
orchestrator alone decides what happens next. The stage never writes to the workspace.

It first checks that the deployed app answers. When it does not answer at all (app-down mode, `app_down.py`) the
problem is diagnosed by starting the deployed commit in the sandbox, and "not reproduced" is never an outcome: an app
that is down is not a problem that cannot be seen. `Reproduced.reproduced_on` records which way it was reproduced.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal

import httpx
import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.pre_qa.app_down import (
    AppDownEnv,
    DbAppDownEnv,
    Diagnosis,
    WorkspaceRestoreError,
    diagnose,
    error_signature_of,
    likely_causes,
)
from aegis_sdlc.ai.common import block, check_gateway, log_prompt, work_item_blocks, work_item_task
from aegis_sdlc.ai.loop import StageLoop
from aegis_sdlc.ai.plan_qa_schemas import Long, Short
from aegis_sdlc.ai.runtime import limits_for
from aegis_sdlc.ai.scaffold import StagePrompts
from aegis_sdlc.ai.tools import ToolSpec, workspace_toolbox
from aegis_sdlc.ai.work_context import NoWorkContext, WorkContext, WorkContextSource
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.integrations.aegis.knowledge_base import KnowledgeBaseClient, knowledge_base_tool
from aegis_sdlc.integrations.app_address import app_client
from aegis_sdlc.integrations.app_http import AppProfile, app_request_tool, load_app_profile
from aegis_sdlc.integrations.app_probe import Probe, probe_app
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.pipeline import stage_audit as _audit
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import (
    REPRODUCED_CODE_ONLY,
    REPRODUCED_DEPLOYED,
    REPRODUCED_SANDBOX,
    AcceptanceCriterion,
    AppDownFacts,
    Failed,
    NeedsInfo,
    NotReproduced,
    Reproduced,
    ReproducedOn,
    StageOutcome,
)
from aegis_sdlc.prompts import load_prompt
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.lifecycle import ensure_workspace
from aegis_sdlc.workspace.tools import WorkspaceTools

type ToolsFactory = Callable[[uuid.UUID], WorkspaceTools]
type AppProfileSource = Callable[[StageContext], Awaitable[AppProfile | None]]

HEALTH_CRITERION = "The app starts and answers its health check"

_APP_DOWN_TASK = (
    "\nThe deployed app is DOWN and the sandbox run could not settle the cause (see the app-down block). Map the "
    "stack frames and log lines of the evidence onto the code, and decide: `reproduced` with cause `code` only when "
    "the evidence points at specific code that fails the way it describes (name the file and function in `steps`, "
    "and the test the coding agent must write to fail on the current code); `needs_info` with a clear question for "
    "a person when it does not. Never answer `not_reproduced`: an app that is down is not a problem that cannot be "
    "seen. Finish."
)

_NO_APP = (
    "This repository has no app URL: you have no app_request tool. Reproduction must rely on the code and the "
    "logs evidence; say so in `evidence` and do not claim a live reproduction."
)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CriterionFinish(_Model):
    """One acceptance criterion as the model writes it."""

    text: Short
    read_only_checkable: bool


class PreQaFinish(_Model):
    """What Pre QA ends with."""

    outcome: Literal["reproduced", "not_reproduced", "needs_info", "failed"]
    cause: Literal["code", "environment"] | None = None
    summary: Long | None = None
    steps: Annotated[list[Short], Field(max_length=20)] = Field(default_factory=list)
    evidence: Long | None = None
    error_signature: Short | None = None
    acceptance_criteria: Annotated[list[CriterionFinish], Field(max_length=10)] = Field(default_factory=list)
    suggested_fix: Long | None = None
    reason: Long | None = None
    question: Long | None = None
    notes: Long | None = None

    @model_validator(mode="after")
    def _complete(self) -> PreQaFinish:
        if self.outcome == "reproduced":
            missing = [
                name
                for name, ok in (
                    ("cause", self.cause is not None),
                    ("summary", bool(self.summary)),
                    ("steps", bool(self.steps)),
                    ("evidence", bool(self.evidence)),
                    ("error_signature", bool(self.error_signature)),
                    ("acceptance_criteria", bool(self.acceptance_criteria)),
                )
                if not ok
            ]
            if missing:
                raise ValueError(f"reproduced needs: {', '.join(missing)}")
            if self.cause == "environment" and not self.suggested_fix:
                raise ValueError("an environment cause needs a suggested_fix")
        elif self.outcome == "needs_info":
            if not self.question:
                raise ValueError("needs_info needs a question")
        elif not self.reason:
            raise ValueError(f"{self.outcome} needs a reason")
        return self


def db_app_profile_source(factory: async_sessionmaker[AsyncSession]) -> AppProfileSource:
    """Reads the app profile of the work item's repository from the database."""

    async def source(ctx: StageContext) -> AppProfile | None:
        async with factory() as session:
            found = (
                await session.execute(
                    sa.select(WorkItem.repository_id, WorkItem.environment).where(
                        WorkItem.id == ctx.work_item.id
                    )
                )
            ).first()
            if found is None or found[0] is None:
                return None
            return await load_app_profile(session, found[0], found[1])

    return source


class PreQaStage:
    """Reproduces the problem for one work item.

    Args:
        loop: The shared agent loop, on the `sdlc_pre_qa` agent.
        sandbox: The sandbox plane (the workspace is created on first use).
        factory: Session factory, for the step log.
        tools_factory: Builds the workspace tools of a work item.
        settings: Budgets and whether fixture sources are allowed.
        context_source: Where the Aegis work context comes from.
        app_profile: Gives the app profile of the item's repository (default: read from the database).
        knowledge_base: The knowledge-base client; without one `kb_search` answers "knowledge base unavailable".
        http_factory: Builds the HTTP client used for the app under test (one per run, closed after it).
        app_down_env: What app-down mode reads from the database (default: the database through `factory`).
    """

    stage = Stage.PRE_QA

    def __init__(
        self,
        loop: StageLoop,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
        tools_factory: ToolsFactory,
        settings: Settings,
        context_source: WorkContextSource | None = None,
        app_profile: AppProfileSource | None = None,
        knowledge_base: KnowledgeBaseClient | None = None,
        http_factory: Callable[[], httpx.AsyncClient] | None = None,
        app_down_env: AppDownEnv | None = None,
    ) -> None:
        self._down_env = app_down_env or DbAppDownEnv(factory, allow_fixtures=settings.sandbox_allow_fixtures)
        self._loop = loop
        self._sandbox = sandbox
        self._factory = factory
        self._tools_factory = tools_factory
        self._settings = settings
        self._context = context_source or NoWorkContext()
        self._app_profile = app_profile or db_app_profile_source(factory)
        self._kb = knowledge_base
        self._http_factory = http_factory or (lambda: app_client(settings.app_network_list))

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Try to reproduce the problem.

        Raises:
            AgentGatewayError: The model gateway failed.
            TimeoutError: The stage deadline passed (raised by the caller's `wait_for`).
        """
        item = ctx.work_item
        await ensure_workspace(
            self._factory,
            self._sandbox,
            work_item_id=item.id,
            allow_fixtures=self._settings.sandbox_allow_fixtures,
        )
        tools = self._tools_factory(item.id)
        wc = await self._fetch_context(ctx)
        profile = await self._app_profile(ctx)
        down: _Down | None = None
        if profile is not None:
            async with self._http_factory() as probe_http:
                probe = await probe_app(profile, probe_http)
            if not probe.up:
                handled = await self._app_down(ctx, wc, probe)
                if isinstance(handled, _Down):
                    down = handled
                else:
                    return handled
        prompt = load_prompt("pre_qa", "v1")
        blocks = work_item_blocks(ctx, wc)
        if profile is None:
            blocks.append(block("app-access", _NO_APP, max_chars=1000))
        if down is not None:
            blocks.append(block("app-down", down.text, max_chars=8000))
        await log_prompt(self._factory, ctx, prompt)

        http = self._http_factory() if profile is not None and down is None else None
        try:
            specs: list[ToolSpec] = workspace_toolbox(
                tools, scope=None, window=self._settings.agent_window_lines
            )
            if profile is not None and http is not None:
                specs.append(app_request_tool(profile, http))
            specs.append(knowledge_base_tool(self._kb, app_id=item.repo_full_name))
            prompts = StagePrompts(
                system=prompt.text,
                task=work_item_task(ctx)
                + (
                    _APP_DOWN_TASK
                    if down is not None
                    else "\nReproduce the reported problem"
                    + (
                        " on the deployed app"
                        if profile is not None
                        else " from the code and the logs evidence"
                    )
                    + ", decide whether the cause is the code or the environment, and finish."
                ),
                context=blocks,
                finish_help="Fill the fields of the outcome you choose.",
            )
            result = check_gateway(
                await self._loop.run(
                    Stage.PRE_QA,
                    ctx,
                    specs,
                    prompts,
                    PreQaFinish,
                    limits=limits_for(
                        self._settings,
                        max_steps=self._settings.planner_max_steps,
                        max_seconds=self._settings.planner_max_seconds,
                        max_tokens=self._settings.planner_max_tokens,
                    ),
                )
            )
        finally:
            if http is not None:
                await http.aclose()
        if result.finish is None:
            if result.status in ("max_steps", "max_seconds", "max_tokens"):
                return Failed(reason="pre_qa_budget_exhausted")
            return Failed(reason=f"pre_qa_{result.status}")
        finish = result.finish
        if finish.outcome == "failed":
            return Failed(reason=policy.redact(finish.reason or "failed")[:500])
        if finish.outcome == "needs_info" or (finish.outcome == "not_reproduced" and down is not None):
            # an app that is down is never "not reproducible": a person says what to look at
            question = finish.question or (
                "The deployed app is down and the code alone does not show why "
                f"({finish.reason or 'no reason given'}). Which component fails, or where are the logs of the crash?"
            )
            await self._decision(ctx, "needs a person", question, {})
            return NeedsInfo(question=policy.redact(question)[:2000])
        if finish.outcome == "not_reproduced":
            outcome: StageOutcome = NotReproduced(reason=policy.redact(finish.reason or "")[:2000])
            await self._decision(ctx, "not reproduced", finish.reason or "", {})
            return outcome
        reproduced = _reproduced(
            finish,
            REPRODUCED_CODE_ONLY
            if down is not None
            else (REPRODUCED_DEPLOYED if profile is not None else None),
            down.facts if down is not None else None,
        )
        if down is not None:
            reproduced = _with_health_check(reproduced)
        await self._decision(
            ctx,
            f"reproduced, cause {reproduced.cause}",
            finish.summary or "",
            {
                "cause": reproduced.cause,
                "error_signature": reproduced.error_signature,
                **({"reproduced_on": reproduced.reproduced_on} if reproduced.reproduced_on else {}),
            },
        )
        return reproduced

    async def _app_down(
        self, ctx: StageContext, wc: WorkContext | None, probe: Probe
    ) -> StageOutcome | _Down:
        """The deployed app does not answer: try the deployed commit in the sandbox and decide from what happens.

        Returns an outcome when the sandbox settles it (same crash: code; starts fine: environment), else the
        material for the model's code-level pass.
        """
        item = ctx.work_item
        evidence = wc.texts() if wc is not None else []
        await _audit.record(
            self._factory,
            ctx,
            kind=StepKind.CHECK,
            decision="deployed app is down",
            rationale=policy.redact(probe.detail)[:500],
        )
        try:
            diagnosis = await diagnose(
                sandbox=self._sandbox,
                env=self._down_env,
                work_item_id=item.id,
                base_branch=item.base_branch,
                probe=probe,
                evidence=evidence,
                timeout_s=self._settings.test_run_timeout_seconds,
            )
        except WorkspaceRestoreError:
            return Failed(reason="pre_qa_workspace_not_restored")
        facts = _facts(probe, diagnosis, evidence)
        if diagnosis.verdict == "same_crash":
            crashed = _startup_failure(item.acceptance_check, probe, diagnosis, facts, evidence)
            await self._decision(
                ctx,
                "app down: the same commit crashes the same way in the sandbox (code issue)",
                crashed.summary,
                {"cause": "code", "reproduced_on": REPRODUCED_SANDBOX, "commit": diagnosis.commit or ""},
            )
            return crashed
        if diagnosis.verdict == "started":
            env_issue = _environment_down(item.acceptance_check, probe, diagnosis, facts, evidence)
            await self._decision(
                ctx,
                "app down: the same commit starts fine in the sandbox (environment issue)",
                env_issue.summary,
                {
                    "cause": "environment",
                    "reproduced_on": REPRODUCED_SANDBOX,
                    "commit": diagnosis.commit or "",
                },
            )
            return env_issue
        await self._decision(
            ctx,
            "app down: the code could not be run in the sandbox (code-level pass)",
            diagnosis.result.detail if diagnosis.result is not None else diagnosis.note,
            {"commit": diagnosis.commit or ""},
        )
        return _Down(facts, _down_text(probe, diagnosis))

    async def _decision(
        self, ctx: StageContext, decision: str, rationale: str, output: dict[str, str]
    ) -> None:
        await _audit.record(
            self._factory, ctx, kind=StepKind.DECISION, decision=decision, rationale=rationale, output=output
        )

    async def _fetch_context(self, ctx: StageContext) -> WorkContext | None:
        try:
            wc = await self._context.fetch(ctx.work_item)
        except Exception as exc:  # the context is optional: the run goes on without it
            await _audit.record(
                self._factory,
                ctx,
                kind=StepKind.CHECK,
                decision="work context unavailable",
                rationale=type(exc).__name__,
            )
            return None
        await _audit.record(
            self._factory,
            ctx,
            kind=StepKind.CHECK,
            decision="work context read",
            rationale="available" if wc is not None else "none",
        )
        return wc


@dataclass(frozen=True)
class _Down:
    """App-down mode goes on to the model: what the probe and the sandbox found, for the prompt and the result."""

    facts: AppDownFacts
    text: str


def _facts(probe: Probe, diagnosis: Diagnosis, evidence: list[str]) -> AppDownFacts:
    result = diagnosis.result
    return AppDownFacts(
        probe=policy.redact(probe.detail)[:600],
        deployed_commit=diagnosis.commit,
        commit_source=diagnosis.commit_source,
        started_in_sandbox=None
        if result is None or result.state == "not_runnable"
        else result.state == "started",
        sandbox_result=policy.redact(_sandbox_summary(diagnosis))[:600],
        likely_causes=likely_causes(evidence) if diagnosis.verdict == "started" else [],
    )


def _sandbox_summary(diagnosis: Diagnosis) -> str:
    detail = diagnosis.result.detail if diagnosis.result is not None else ""
    return f"{detail}. {diagnosis.note}".strip(" .") if diagnosis.note else detail or "not run"


def _short(commit: str | None) -> str:
    return commit[:12] if commit else "an unknown commit"


def _down_text(probe: Probe, diagnosis: Diagnosis) -> str:
    lines = [
        f"The deployed app does not answer: {probe.detail}.",
        f"Deployed commit: {_short(diagnosis.commit)} (from {diagnosis.commit_source}).",
    ]
    result = diagnosis.result
    if result is None:
        lines.append(f"It was not started in the sandbox: {diagnosis.note}.")
    else:
        lines.append(f"Starting it in the sandbox: {result.detail}.")
        if result.state == "not_runnable":
            lines.append("So the code could not be run: reason from the stack frames and the code.")
        elif result.state == "crashed":
            lines.append("It failed there, but not (clearly) like the incident says.")
        if diagnosis.note:
            lines.append(diagnosis.note + ".")
        if result.log:
            lines.append("Sandbox startup log (tail):\n" + result.log[-3000:])
    return "\n".join(lines)


def _criteria(acceptance_check: str) -> list[AcceptanceCriterion]:
    found = [AcceptanceCriterion(text=HEALTH_CRITERION, read_only_checkable=True)]
    if acceptance_check.strip():
        found.append(
            AcceptanceCriterion(text=policy.redact(acceptance_check.strip())[:600], read_only_checkable=False)
        )
    return found


def _with_health_check(reproduced: Reproduced) -> Reproduced:
    if any("health" in c.text.lower() for c in reproduced.acceptance_criteria):
        return reproduced
    return reproduced.model_copy(
        update={
            "acceptance_criteria": [
                AcceptanceCriterion(text=HEALTH_CRITERION, read_only_checkable=True),
                *reproduced.acceptance_criteria,
            ]
        }
    )


def _excerpt(evidence: list[str], log: str) -> str:
    tail = "\n".join(log.strip().splitlines()[-12:])
    seen = "\n".join(line for text in evidence[:2] for line in text.strip().splitlines()[-4:])
    parts = []
    if seen:
        parts.append(f"Aegis evidence:\n{seen}")
    if tail:
        parts.append(f"Sandbox startup log (tail):\n{tail}")
    return "\n\n".join(parts)


def _startup_failure(
    acceptance_check: str, probe: Probe, diagnosis: Diagnosis, facts: AppDownFacts, evidence: list[str]
) -> Reproduced:
    assert diagnosis.result is not None
    commit = _short(diagnosis.commit)
    signature = error_signature_of(evidence, diagnosis.result.log)
    shown = policy.redact(probe.detail)[:200]
    return Reproduced(
        cause="code",
        summary=policy.redact(
            f"The deployed app is down. Commit {commit} (from {diagnosis.commit_source}) fails to start the same "
            f"way in the sandbox ({signature}), so the fault is in the code."
        )[:4000],
        evidence=policy.redact(
            f"Deployed app: {probe.detail}. Sandbox: {diagnosis.result.detail}.\n"
            f"{_excerpt(evidence, diagnosis.result.log)}"
        )[:4000],
        steps=[
            f"Check the deployed app: it does not answer ({shown})",
            f"Start commit {commit} in the sandbox with the repository's run profile, with no other services",
            f"The app fails to start with the same error as the incident ({signature})",
        ],
        error_signature=policy.redact(signature)[:600],
        acceptance_criteria=_criteria(acceptance_check),
        reproduced_on=REPRODUCED_SANDBOX,
        app_down=facts,
    )


def _environment_down(
    acceptance_check: str, probe: Probe, diagnosis: Diagnosis, facts: AppDownFacts, evidence: list[str]
) -> Reproduced:
    assert diagnosis.result is not None
    commit = _short(diagnosis.commit)
    shown = policy.redact(probe.detail)[:200]
    return Reproduced(
        cause="environment",
        summary=policy.redact(
            f"The deployed app is down, but commit {commit} (from {diagnosis.commit_source}) starts and answers in "
            "the sandbox, so the code is not the cause: something in the deployed environment is."
        )[:4000],
        evidence=policy.redact(
            f"Deployed app: {probe.detail}. Sandbox: commit {commit}: {diagnosis.result.detail}.\n"
            f"{_excerpt(evidence, '')}"
        )[:4000],
        steps=[
            f"Check the deployed app: it does not answer ({shown})",
            f"Start commit {commit} in the sandbox with the repository's run profile",
            "The app starts and answers there",
        ],
        suggested_fix=policy.redact(
            "Check the deployed environment, not the code. Likely causes from the logs: "
            + "; ".join(facts.likely_causes)
            + ". After fixing it, confirm the app answers its health check."
        )[:4000],
        error_signature=policy.redact(error_signature_of(evidence, ""))[:600],
        acceptance_criteria=_criteria(acceptance_check),
        reproduced_on=REPRODUCED_SANDBOX,
        app_down=facts,
    )


def _reproduced(
    finish: PreQaFinish, reproduced_on: ReproducedOn | None = None, app_down: AppDownFacts | None = None
) -> Reproduced:
    assert finish.cause is not None  # PreQaFinish vets it
    return Reproduced(
        reproduced_on=reproduced_on,
        app_down=app_down,
        cause=finish.cause,
        evidence=policy.redact(finish.evidence or "")[:4000],
        steps=[policy.redact(s) for s in finish.steps],
        summary=policy.redact(finish.summary or "")[:4000],
        suggested_fix=policy.redact(finish.suggested_fix)[:4000] if finish.suggested_fix else None,
        error_signature=policy.redact(finish.error_signature or "")[:600],
        acceptance_criteria=[
            AcceptanceCriterion(text=policy.redact(c.text), read_only_checkable=c.read_only_checkable)
            for c in finish.acceptance_criteria
        ],
    )
