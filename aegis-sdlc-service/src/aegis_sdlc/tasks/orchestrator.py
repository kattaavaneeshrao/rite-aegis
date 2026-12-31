"""Tasks: run a stage, admit queued items, apply a signal, tick. Thin wrappers over `orchestrator`."""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.gateway import llm_client_from_settings
from aegis_sdlc.celery_app import celery_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.graph.retention import forget_graph
from aegis_sdlc.graph.runner import (
    GRAPH_STAGES,
    CountingLLM,
    resume_graph,
    run_graph_for_stage,
    stage_of_run,
    work_item_of_run,
)
from aegis_sdlc.integrations.code_hosts.port import MergeRequestHost
from aegis_sdlc.integrations.code_hosts.provider import (
    CodeHosts,
    RoutingMergeRequests,
    other_hosts_configured,
)
from aegis_sdlc.integrations.code_hosts.token_sandbox import TokenedSandbox
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.outcomes import parse_signal
from aegis_sdlc.pipeline.registry import default_registry
from aegis_sdlc.pipeline.stage_run import execute_stage_run
from aegis_sdlc.pipeline.tick import tick
from aegis_sdlc.sandbox.client import HttpSandboxClient, SandboxClient
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.tasks.dispatch import CeleryDispatcher
from aegis_sdlc.tasks.runtime import run_task


@celery_app.task(name="stages.run")
def run_stage_task(stage_run_id: str) -> bool:
    """Execute one stage run. Returns False if the run was not waiting to start."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> bool:
        # the tester needs the sandbox; without one it stays `stage_not_built`
        sandbox = HttpSandboxClient.from_settings(settings) if settings.sandbox_url else None
        # with the GitHub App or a GitLab, Bitbucket or Azure DevOps token, the publisher pushes and opens pull or merge requests (the provider of
        # each repository picks the host), and clones of private repositories get a token
        hosts = (
            CodeHosts.from_settings(settings)
            if settings.github_configured or other_hosts_configured(settings)
            else None
        )
        stage_sandbox: SandboxClient | None = sandbox
        host: MergeRequestHost | None = None
        if hosts is not None and sandbox is not None:
            stage_sandbox = TokenedSandbox(sandbox, hosts.github, hosts)
            host = RoutingMergeRequests(settings, hosts, sandbox, factory)
        llm = llm_client_from_settings(settings, signer)
        # the agents' calls are counted for the work item's token budget (the deciders count their own)
        counter = CountingLLM(llm)
        run_id = uuid.UUID(stage_run_id)
        try:
            registry = default_registry(
                settings,
                factory,
                stage_sandbox,
                signer=signer,
                llm=counter,
                merge_requests=host,
                github=hosts,
            )
            # every stage runs in the work item's LangGraph graph, where the Supervisor decides the next step; only a
            # run of the retired QA stage (rows written before the v5 flow) runs the old way, and every run does when
            # the graph is switched off (`SDLC_ORCHESTRATOR=pipeline`)
            if settings.orchestrator == "pipeline":
                item_id = await work_item_of_run(factory, run_id)
                if item_id is not None:
                    await forget_graph(factory, str(item_id))
            elif await stage_of_run(factory, run_id) in GRAPH_STAGES:
                return await run_graph_for_stage(
                    factory,
                    stage_run_id=run_id,
                    registry=registry,
                    llm=llm,
                    counter=counter,
                    settings=settings,
                    dispatcher=CeleryDispatcher(),
                )
            return await execute_stage_run(
                factory,
                stage_run_id=run_id,
                registry=registry,
                settings=settings,
                dispatcher=CeleryDispatcher(),
            )
        finally:
            if hosts is not None:
                await hosts.aclose()
            if sandbox is not None:
                await sandbox.aclose()

    return asyncio.run(run_task(work))


@celery_app.task(name="graph.resume")
def resume_graph_task(work_item_id: str) -> bool:
    """Wake a work item's graph: a signal arrived, or its decider's model may answer again."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> bool:
        if settings.orchestrator == "pipeline":
            # the graph is switched off: the earlier pipeline applies signals itself
            return False
        return await resume_graph(
            factory,
            work_item_id=uuid.UUID(work_item_id),
            llm=llm_client_from_settings(settings, signer),
            settings=settings,
            dispatcher=CeleryDispatcher(),
        )

    return asyncio.run(run_task(work))


@celery_app.task(name="orchestrator.admit")
def admit_task() -> int:
    """Admit queued work items into free slots. Returns how many stage runs were started."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> int:
        return len(await service.admit(factory, settings=settings, dispatcher=CeleryDispatcher()))

    return asyncio.run(run_task(work))


@celery_app.task(name="orchestrator.signal")
def signal_task(work_item_id: str, signal_json: str) -> None:
    """Apply an outside signal (JSON of `orchestrator.outcomes.Signal`) to a work item."""
    signal = parse_signal(signal_json)

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> None:
        await service.on_signal(
            factory,
            work_item_id=uuid.UUID(work_item_id),
            signal=signal,
            settings=settings,
            dispatcher=CeleryDispatcher(),
        )

    asyncio.run(run_task(work))


@celery_app.task(name="orchestrator.tick")
def tick_task() -> int:
    """Beat task (every 60 s): recover stuck work, time out, remind, admit. Returns how many things it acted on."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> int:
        if settings.sandbox_url is None or settings.sandbox_token is None:
            return sum(vars(await tick(factory, settings=settings, dispatcher=CeleryDispatcher())).values())
        sandbox = HttpSandboxClient.from_settings(settings)
        try:
            result = await tick(factory, settings=settings, dispatcher=CeleryDispatcher(), sandbox=sandbox)
        finally:
            await sandbox.aclose()
        return sum(vars(result).values())

    return asyncio.run(run_task(work))
