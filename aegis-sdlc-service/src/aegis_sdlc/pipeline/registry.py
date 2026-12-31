"""Which runner handles which stage."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.coder.stage import CoderStage, TesterRunner
from aegis_sdlc.agents.deploy_check.stage import DeployCheckerStage, DeployGitHub
from aegis_sdlc.agents.dev_qa.stage import TesterStage
from aegis_sdlc.agents.planner.stage import PlannerStage
from aegis_sdlc.agents.post_qa.stage import PostQaStage
from aegis_sdlc.agents.pre_qa.stage import PreQaStage
from aegis_sdlc.agents.pull_request.stage import PublisherStage
from aegis_sdlc.agents.reviewer.stage import ReviewerStage
from aegis_sdlc.agents.security_scan.stage import ScannerStage
from aegis_sdlc.ai.gateway import LLMClient, llm_client_from_settings
from aegis_sdlc.ai.graph_loop import graph_loop
from aegis_sdlc.ai.loop import StageLoop
from aegis_sdlc.ai.work_context import AegisWorkContextSource, WorkContextSource
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.aegis.knowledge_base import KnowledgeBaseClient
from aegis_sdlc.integrations.aegis.work_context import WorkContextClient
from aegis_sdlc.integrations.code_hosts.port import LocalMergeRequestHost, MergeRequestHost
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.pipeline.base import StageContext, StageRunner
from aegis_sdlc.pipeline.outcomes import Failed, StageOutcome
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.revisions import DbRevisionStore
from aegis_sdlc.workspace.tools import WorkspaceTools

# the lifecycle of a work item (v5 flow, docs/v5-plan.md section 1): the order the stages run in. `Stage.QA` is not
# in it: its enum member and module stay for rows written before the v5 flow. Pre QA, the deployment check and Post
# QA have no implementation yet, so their runners are `UnavailableStage` like any stage that is not built.
LIFECYCLE: tuple[Stage, ...] = (
    Stage.PRE_QA,
    Stage.PLANNER,
    Stage.CODER,
    Stage.TESTER,
    Stage.SCANNER,
    Stage.REVIEWER,
    Stage.PUBLISHER,
    Stage.DEPLOY_CHECKER,
    Stage.POST_QA,
)


class UnavailableStage:
    """Stands in until the real stage exists: every run fails with `stage_not_built`."""

    def __init__(self, stage: Stage) -> None:
        self.stage = stage

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Report that this stage is not built."""
        return Failed(reason="stage_not_built")


class StageRegistry:
    """A runner for every stage of the lifecycle."""

    def __init__(self, runners: Mapping[Stage, StageRunner]) -> None:
        missing = [stage.value for stage in LIFECYCLE if stage not in runners]
        if missing:
            raise ValueError(f"no runner for stage(s): {', '.join(missing)}")
        self._runners = dict(runners)

    def runner_for(self, stage: Stage) -> StageRunner:
        """Return the runner registered for `stage`."""
        return self._runners[stage]


def default_registry(
    settings: Settings,
    factory: async_sessionmaker[AsyncSession] | None = None,
    sandbox: SandboxClient | None = None,
    *,
    signer: Signer | None = None,
    loop: StageLoop | None = None,
    llm: LLMClient | None = None,
    context_source: WorkContextSource | None = None,
    merge_requests: MergeRequestHost | None = None,
    github: DeployGitHub | CodeHosts | None = None,
) -> StageRegistry:
    """The production registry: the stages in lifecycle order, real wherever their inputs exist.

    Args:
        settings: Service settings.
        factory: Session factory, for the stages that store rows.
        sandbox: The sandbox plane; the tester and the scanner are real only when there is one (`SDLC_SANDBOX_URL`
            is set), and so is everything built on them.
        signer: Our signing key. With it the shared Aegis LLM client and the work-context client are built from the
            settings; without it (and without `loop`) the model stages (Planner, Coder, Reviewer) stay `stage_not_built`.
        loop: The shared agent loop (`ai.graph_loop.GraphLoop`: each agent's turns checkpointed in the work item's graph). Built from `llm` (or `signer`) when not given.
            The Planner, Coder and Reviewer all run on it, each on its own agent key.
        llm: The gateway client (`agents.llm`), when the loop is built here.
        context_source: Where the Aegis work context comes from (Aegis's `GET /sdlc/work-context/{incident_id}`).
        merge_requests: The merge-request host (the GitHub App adapter, built by the task when the App is configured).
            Without one, local and test runs get the no-op local host and production keeps the publisher unavailable.
        github: The host reads of the deployment checker (the task passes its `CodeHosts`, or a `GitHubApi`); without it, and without
            a session factory, that stage stays `stage_not_built`.
    """
    runners: dict[Stage, StageRunner] = {stage: UnavailableStage(stage) for stage in LIFECYCLE}
    if factory is not None and github is not None:
        runners[Stage.DEPLOY_CHECKER] = DeployCheckerStage(github, factory, settings)
    if factory is None or sandbox is None:
        return StageRegistry({stage: runners[stage] for stage in LIFECYCLE})

    def tools_for(work_item_id: uuid.UUID) -> WorkspaceTools:
        return WorkspaceTools(sandbox, work_item_id, RepoPolicy())

    def coder_tools_for(work_item_id: uuid.UUID, round_: int, carried: Sequence[str]) -> WorkspaceTools:
        # base plus QA's test (carried) plus the Coder's edit set; only the Coder's own edits count against the caps
        return WorkspaceTools(
            sandbox,
            work_item_id,
            RepoPolicy(
                max_files_changed=settings.max_files_changed, max_lines_changed=settings.max_lines_changed
            ),
            DbRevisionStore(factory, work_item_id, round_),
            carried=carried,
        )

    agent_llm = llm if llm is not None else (llm_client_from_settings(settings, signer) if signer else None)
    agent_loop = (
        loop if loop is not None else (graph_loop(settings, agent_llm, factory) if agent_llm else None)
    )
    source = context_source
    if source is None and signer is not None:
        source = AegisWorkContextSource(
            WorkContextClient(
                base_url=settings.aegis_base_url,
                signer=signer,
                service_id=settings.service_id,
                audience=settings.aegis_audience,
            )
        )

    tester = TesterStage(sandbox, factory, tools_for, settings)
    if agent_loop is not None:
        kb = (
            KnowledgeBaseClient(
                base_url=settings.aegis_base_url,
                signer=signer,
                service_id=settings.service_id,
                audience=settings.aegis_audience,
            )
            if signer is not None
            else None
        )
        runners[Stage.PRE_QA] = PreQaStage(
            agent_loop, sandbox, factory, tools_for, settings, source, knowledge_base=kb
        )
        runners[Stage.PLANNER] = PlannerStage(
            agent_loop, sandbox, factory, tools_for, settings, source, knowledge_base=kb
        )
        runners[Stage.CODER] = CoderStage(
            agent_loop, coder_tools_for, TesterRunner(tester), factory, settings
        )
    runners[Stage.TESTER] = tester
    runners[Stage.SCANNER] = ScannerStage(sandbox, factory, settings)
    if agent_loop is not None:
        runners[Stage.REVIEWER] = ReviewerStage(agent_loop, factory, tools_for, settings)
        runners[Stage.POST_QA] = PostQaStage(agent_loop, factory, settings)
    host = merge_requests
    if host is None and settings.app_env != "production":
        host = LocalMergeRequestHost()
    if host is not None:
        runners[Stage.PUBLISHER] = PublisherStage(host, tools_for, settings.github_labels)
    return StageRegistry({stage: runners[stage] for stage in LIFECYCLE})
