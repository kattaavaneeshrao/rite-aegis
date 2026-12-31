"""The Planner (PLANNING, `sdlc_planner`): reads the work item and the repository, read-only, and plans the change.

Its input is the work item, what Pre QA reproduced (steps, evidence, error signature, acceptance criteria: untrusted
data) and, on a retry, the incident's sub ledger and the Post QA failure that sent the item back. Tools: the
repository's read-only tools and `kb_search` (the knowledge base, optional).

Outcomes: `PlanReady` (its `affected_files` become the Coder's edit allow-list; the Coder may add a new test file named
like a test, nothing else of the tests), `NeedsInfo` (a question to Aegis) or `Failed`. The orchestrator alone decides
what happens next. The stage never writes to the workspace.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.planner.repomap import build_repo_map, hints_from
from aegis_sdlc.ai.common import block, check_gateway, log_prompt, work_item_blocks, work_item_task
from aegis_sdlc.ai.loop import StageLoop
from aegis_sdlc.ai.plan_qa_schemas import AffectedFile, PlannerFinish
from aegis_sdlc.ai.runtime import limits_for
from aegis_sdlc.ai.scaffold import ContextBlock, StagePrompts
from aegis_sdlc.ai.tools import ToolSpec, workspace_toolbox
from aegis_sdlc.ai.work_context import NoWorkContext, WorkContext, WorkContextSource
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, Stage, StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.knowledge_base import KnowledgeBaseClient, knowledge_base_tool
from aegis_sdlc.models.tables import SubLedger
from aegis_sdlc.pipeline import stage_audit as _audit
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import Failed, NeedsInfo, PlanReady, Reproduced, StageOutcome
from aegis_sdlc.prompts import load_prompt
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.lifecycle import ensure_workspace
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceToolError, WorkspaceTools

type ToolsFactory = Callable[[uuid.UUID], WorkspaceTools]

# v3: Pre QA decides reproducibility; the Planner reads Pre QA's reproduction and, on a retry, the sub ledger.
# The data-handling preamble is the v2 one, which v3 was written against.
PROMPT_VERSION = "v3"
PREAMBLE_VERSION = "v2"
PLAN_TEXT_CHARS = 8000
PRE_QA_CHARS = 8000
SUB_LEDGER_CHARS = 8000
POST_QA_CHARS = 4000


@dataclass(frozen=True)
class RetryHistory:
    """What a later round of one work item is told: the incident's sub ledger and the last failed Post QA check."""

    sub_ledger: dict[str, JsonValue] | None = None
    post_qa_details: str | None = None


type RetryHistorySource = Callable[[StageContext], Awaitable[RetryHistory]]


def db_retry_history_source(factory: async_sessionmaker[AsyncSession]) -> RetryHistorySource:
    """Reads the incident's sub ledger and the details of the work item's latest `post_qa_failed` event."""

    async def source(ctx: StageContext) -> RetryHistory:
        async with factory() as session:
            row = await session.get(SubLedger, (ctx.work_item.client_id, ctx.work_item.incident_id))
            failed = await events_repo.latest_data(session, ctx.work_item.id, EventType.POST_QA_FAILED)
        details = failed.get("details") if failed is not None else None
        return RetryHistory(
            sub_ledger=row.data if row is not None else None,
            post_qa_details=details if isinstance(details, str) and details else None,
        )

    return source


class PlannerStage:
    """Plans the change for one work item.

    Args:
        loop: The shared agent loop (`agents.loop`), on the `sdlc_planner` agent.
        sandbox: The sandbox plane (the workspace is created on first use).
        factory: Session factory, for the step log.
        tools_factory: Builds the workspace tools of a work item.
        settings: Budgets and whether fixture sources are allowed.
        context_source: Where the Aegis work context comes from.
        repo: Repository policy used to vet the plan's file list.
        knowledge_base: The knowledge-base client behind `kb_search` (without one, the tool says it is unavailable).
        history: Reads the sub ledger and the Post QA failure of a retry (default: from the database).
    """

    stage = Stage.PLANNER

    def __init__(
        self,
        loop: StageLoop,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
        tools_factory: ToolsFactory,
        settings: Settings,
        context_source: WorkContextSource | None = None,
        repo: RepoPolicy | None = None,
        knowledge_base: KnowledgeBaseClient | None = None,
        history: RetryHistorySource | None = None,
    ) -> None:
        self._loop = loop
        self._sandbox = sandbox
        self._factory = factory
        self._tools_factory = tools_factory
        self._settings = settings
        self._context = context_source or NoWorkContext()
        self._repo = repo or RepoPolicy()
        self._kb = knowledge_base
        self._history = history or db_retry_history_source(factory)

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Plan the change.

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
        pre_qa = _pre_qa_outcome(ctx)
        history = await self._history_for(ctx)
        # a retry: a later round of this item, a failed Post QA, or a new item for an incident that was tried before
        # (Oversight reopened it); the sub ledger then holds the earlier work items' attempts
        retry = (
            ctx.round > 1
            or history.post_qa_details is not None
            or _has_earlier_attempts(history.sub_ledger, str(item.id))
        )
        prompt = load_prompt("planner", PROMPT_VERSION, preamble=PREAMBLE_VERSION)
        blocks = work_item_blocks(ctx, wc)
        if pre_qa is not None:
            blocks.append(_pre_qa_block(pre_qa))
        if retry:
            await self._log_check(
                ctx,
                "retry history read",
                f"round {ctx.round}; sub ledger {'yes' if history.sub_ledger is not None else 'no'}; "
                f"post QA details {'yes' if history.post_qa_details else 'no'}",
            )
            blocks.extend(_retry_blocks(history))
        blocks.append(await self._repo_map_block(ctx, tools, wc, pre_qa))
        await log_prompt(self._factory, ctx, prompt)

        async def vet(finish: PlannerFinish) -> str | None:
            if finish.outcome != "plan_ready":
                return None
            problems = await self._vet_files(finish.affected_files, tools)
            if not problems:
                return None
            await self._log_check(ctx, "plan files rejected", "; ".join(problems))
            return "The plan was rejected by the service:\n" + "\n".join(f"- {p}" for p in problems)

        task = (
            work_item_task(ctx)
            + "\nRead the repository (read-only) and finish with the change plan, a question or a failure."
        )
        if retry:
            task += (
                f"\nThis is a retry (round {ctx.round}): an earlier attempt at this incident (an earlier round or an "
                "earlier work item) was merged and deployed, "
                "and the sub-ledger and post-qa-failure data, when present, say what was tried and why the deployed "
                "app still misbehaved. Plan the next change so that it fixes that."
            )
        prompts = StagePrompts(
            system=prompt.text,
            task=task,
            context=blocks,
            finish_help="Fill the fields of the outcome you choose.",
        )
        specs: list[ToolSpec] = workspace_toolbox(tools, scope=None, window=self._settings.agent_window_lines)
        specs.append(knowledge_base_tool(self._kb, app_id=item.repo_full_name))
        result = check_gateway(
            await self._loop.run(
                Stage.PLANNER,
                ctx,
                specs,
                prompts,
                PlannerFinish,
                limits=limits_for(
                    self._settings,
                    max_steps=self._settings.planner_max_steps,
                    max_seconds=self._settings.planner_max_seconds,
                    max_tokens=self._settings.planner_max_tokens,
                ),
                finish_check=vet,
            )
        )
        if result.finish is None:
            if result.status in ("max_steps", "max_seconds", "max_tokens"):
                return Failed(reason="planner_budget_exhausted")
            return Failed(reason=f"planner_{result.status}")
        finish = result.finish
        if finish.outcome == "needs_info":
            return NeedsInfo(question=finish.question or "")
        if finish.outcome == "failed":
            return Failed(reason=policy.redact(finish.reason or "failed")[:500])
        outcome = _plan_ready(finish)
        await _audit.record(
            self._factory,
            ctx,
            kind=StepKind.DECISION,
            decision="plan ready",
            rationale=finish.root_cause or "",
            output={"affected_files": list(outcome.affected_files), "classification": finish.classification},
        )
        return outcome

    async def _fetch_context(self, ctx: StageContext) -> WorkContext | None:
        try:
            wc = await self._context.fetch(ctx.work_item)
        except Exception as exc:  # the context is optional: the run goes on without it
            await self._log_check(ctx, "work context unavailable", type(exc).__name__)
            return None
        await self._log_check(ctx, "work context read", "available" if wc is not None else "none")
        return wc

    async def _history_for(self, ctx: StageContext) -> RetryHistory:
        try:
            return await self._history(ctx)
        except Exception as exc:  # the history is an aid: a retry is still planned without it
            await self._log_check(ctx, "retry history unavailable", type(exc).__name__)
            return RetryHistory()

    async def _repo_map_block(
        self, ctx: StageContext, tools: WorkspaceTools, wc: WorkContext | None, pre_qa: Reproduced | None
    ) -> ContextBlock:
        texts = [ctx.work_item.acceptance_check, *(wc.texts() if wc else [])]
        if pre_qa is not None:
            texts += [pre_qa.summary, pre_qa.evidence, *pre_qa.steps]
        paths, names = hints_from(texts)
        try:
            repo_map = await build_repo_map(
                tools, path_hints=paths, name_hints=names, token_budget=self._settings.repo_map_tokens
            )
        except WorkspaceToolError as exc:
            await self._log_check(ctx, "repo map failed", exc.code)
            return ContextBlock(
                "repository-map",
                "The repository map could not be built; use list_files and search to explore.",
            )
        await self._log_check(
            ctx, "repo map built", f"{repo_map.files_shown} of {repo_map.files_ranked} ranked files shown"
        )
        return block("repository-map", repo_map.text, max_chars=self._settings.repo_map_tokens * 5)

    async def _vet_files(self, files: list[AffectedFile], tools: WorkspaceTools) -> list[str]:
        """Refuse what the Coder may not touch: hidden, protected, test configuration, existing tests.

        The Coder may add a new test file named like a test (the same rule the Coder's edit policy applies), so such a
        file passes when it does not exist yet; an existing test, CI or build file is refused.
        """
        problems: list[str] = []
        for entry in files:
            try:
                path = policy.normalize_path(entry.path)
            except policy.PathError as exc:
                problems.append(f"{entry.path}: {exc}")
                continue
            new_test = (
                entry.change == "create" and policy.is_test_path(path) and policy.has_test_file_shape(path)
            )
            if policy.is_hidden(path):
                problems.append(f"{path}: not available")
            elif policy.is_protected(path, self._repo):
                problems.append(f"{path}: protected, the Coder may not edit it")
            elif policy.is_test_infrastructure(path):
                problems.append(
                    f"{path}: test configuration, build and dependency files are not the Coder's to change"
                )
            elif policy.is_test_path(path) and not new_test:
                problems.append(
                    f"{path}: the Coder may only add a new test file (change create, named like a test); it may not "
                    "change or delete an existing test"
                )
            elif entry.change == "modify":
                try:
                    await tools.read(path, 1, 1)
                except WorkspaceToolError as exc:
                    problems.append(f"{path}: cannot modify ({exc.code}); does it exist?")
            else:
                parent = path.rpartition("/")[0]
                try:
                    await tools.tree(parent, depth=1)
                except WorkspaceToolError:
                    problems.append(f"{path}: the directory {parent or '.'} does not exist")
                    continue
                if new_test and await _exists(tools, path):
                    problems.append(f"{path}: already exists; a new test file needs a new name")
        return problems

    async def _log_check(self, ctx: StageContext, decision: str, rationale: str) -> None:
        await _audit.record(self._factory, ctx, kind=StepKind.CHECK, decision=decision, rationale=rationale)


def _pre_qa_outcome(ctx: StageContext) -> Reproduced | None:
    """What Pre QA reproduced for this item (its latest stage result); None when it never went through Pre QA."""
    for past in reversed(ctx.previous_outcomes):
        if past.stage is Stage.PRE_QA and isinstance(past.outcome, Reproduced):
            return past.outcome
    return None


def _pre_qa_block(pre: Reproduced) -> ContextBlock:
    """Pre QA's reproduction as one data block: the steps, the evidence, the error signature and the criteria."""
    lines = [f"Cause: {pre.cause}"]
    if pre.summary:
        lines.append(f"Summary: {pre.summary}")
    if pre.steps:
        lines += ["Steps:", *(f"{i}. {step}" for i, step in enumerate(pre.steps, start=1))]
    if pre.evidence:
        lines.append(f"Evidence: {pre.evidence}")
    if pre.error_signature:
        lines.append(f"Error signature: {pre.error_signature}")
    if pre.acceptance_criteria:
        lines.append("Acceptance criteria:")
        lines += [
            f"- {c.text} (read-only checkable: {'yes' if c.read_only_checkable else 'no'})"
            for c in pre.acceptance_criteria
        ]
    return block("pre-qa-reproduction", "\n".join(lines), max_chars=PRE_QA_CHARS)


def _has_earlier_attempts(sub_ledger: dict[str, JsonValue] | None, item_id: str) -> bool:
    """True when the incident's sub ledger records an attempt by another work item."""
    attempts = sub_ledger.get("attempts") if sub_ledger is not None else None
    if not isinstance(attempts, list):
        return False
    return any(isinstance(a, dict) and a.get("work_item_id") not in (None, item_id) for a in attempts)


def _retry_blocks(history: RetryHistory) -> list[ContextBlock]:
    """The incident's sub ledger (as JSON) and the last failed Post QA check, as capped data blocks."""
    blocks: list[ContextBlock] = []
    if history.sub_ledger is not None:
        ledger = json.dumps(history.sub_ledger, ensure_ascii=False, sort_keys=True)
        blocks.append(block("sub-ledger", ledger, max_chars=SUB_LEDGER_CHARS))
    if history.post_qa_details:
        blocks.append(block("post-qa-failure", history.post_qa_details, max_chars=POST_QA_CHARS))
    return blocks


async def _exists(tools: WorkspaceTools, path: str) -> bool:
    try:
        await tools.read(path, 1, 1)
    except WorkspaceToolError:
        return False
    return True


def _plan_ready(finish: PlannerFinish) -> PlanReady:
    files = [policy.normalize_path(f.path) for f in finish.affected_files]
    lines = [
        f"Classification: {finish.classification or 'defect'}",
        f"Root cause: {finish.root_cause}",
        "Acceptance criteria:",
        *(f"- {c}" for c in finish.acceptance_criteria),
    ]
    if finish.technical_checks:
        lines += ["Technical checks:", *(f"- {c}" for c in finish.technical_checks)]
    lines += [
        "Steps:",
        *(f"{i}. {s.file}: {s.what}" for i, s in enumerate(finish.steps, start=1)),
        "Files:",
        *(f"- {path} ({f.change}): {f.why}" for path, f in zip(files, finish.affected_files, strict=True)),
    ]
    if finish.must_not_change:
        lines += ["Must not change:", *(f"- {m}" for m in finish.must_not_change)]
    if finish.risks:
        lines += ["Risks:", *(f"- {r}" for r in finish.risks)]
    text = policy.redact("\n".join(lines))[:PLAN_TEXT_CHARS]
    return PlanReady(
        plan=text,
        # whether the problem reproduces is Pre QA's decision; a finished plan always goes on to the Coder
        reproducible=True,
        affected_files=files,
        acceptance_criteria=[policy.redact(c) for c in finish.acceptance_criteria],
        test_hint=policy.redact(finish.test_hint)[:1000] if finish.test_hint else None,
    )
