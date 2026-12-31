"""The publisher: gating on a clean review, redaction, the host port and the local no-op host."""

from __future__ import annotations

import uuid
from dataclasses import replace

import pytest

from aegis_sdlc.agents.pull_request.stage import PublisherStage
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.code_hosts.port import (
    LocalMergeRequestHost,
    MergeRequestRef,
    MergeRequestSpec,
    PublishRefused,
)
from aegis_sdlc.pipeline.base import PreviousOutcome, StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import (
    ChangeReady,
    Failed,
    NoBlockers,
    PlanReady,
    Published,
    StageOutcome,
)
from aegis_sdlc.workspace.tools import WorkspaceTools

DIFF = "diff --git a/app.py b/app.py\n--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-a\n+b\n"


class _Tools:
    def __init__(self, diff: str) -> None:
        self._diff = diff

    async def diff(self) -> str:
        return self._diff


def _stage(host: object, diff: str = DIFF) -> PublisherStage:
    def factory(_: uuid.UUID) -> WorkspaceTools:
        return _Tools(diff)  # type: ignore[return-value]

    return PublisherStage(host, factory)  # type: ignore[arg-type]


def _ctx(
    outcomes: tuple[StageOutcome, ...],
    *,
    pr_number: int | None = None,
    head_sha: str | None = None,
    round_: int = 0,
) -> StageContext:
    item = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-1",
        diagnosis_id="D-1",
        plan_id="PLAN-1",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check="check",
        reproducible=None,
        branch_name=None,
        pr_number=pr_number,
        pr_url=None,
        head_sha=head_sha,
    )
    return StageContext(
        stage=Stage.PUBLISHER,
        stage_run_id=uuid.uuid4(),
        attempt=1,
        round=round_,
        work_item=item,
        previous_outcomes=tuple(PreviousOutcome(Stage.PLANNER, 0, o) for o in outcomes),
    )


_OK: tuple[StageOutcome, ...] = (
    PlanReady(plan="fix it", reproducible=True),
    ChangeReady(summary="changed", files=["app.py"]),
    NoBlockers(findings=[], result=None),
)


async def test_an_unreviewed_item_is_not_published() -> None:
    host = LocalMergeRequestHost()
    outcome = await _stage(host).run(_ctx(_OK[:2]))

    assert outcome == Failed(reason="not_reviewed")
    assert host.opened == {}


async def test_an_empty_diff_is_refused() -> None:
    host = LocalMergeRequestHost()

    assert await _stage(host, "  \n").run(_ctx(_OK)) == Failed(reason="empty_change")
    assert host.opened == {}


async def test_the_local_host_publishes_without_pushing_and_pushes_only_diff_paths() -> None:
    host = LocalMergeRequestHost()
    outcome = await _stage(host).run(_ctx(_OK))

    assert isinstance(outcome, Published)
    assert outcome.first is True
    assert outcome.pr_url.startswith("local://acme/shop/pull/1")
    assert outcome.head_sha
    (spec,) = host.opened.values()
    assert spec.paths == ("app.py",)
    assert spec.base_branch == "main"
    assert spec.branch_name == outcome.branch


async def test_a_rework_round_is_not_first_and_stays_on_the_same_branch() -> None:
    host = LocalMergeRequestHost()
    ctx = _ctx(_OK)
    first = await _stage(host).run(ctx)
    assert isinstance(first, Published)
    item = replace(ctx.work_item, pr_number=1, head_sha=first.head_sha)
    again = await _stage(host).run(replace(ctx, work_item=item, round=1))

    assert isinstance(again, Published)
    assert again.first is False
    (spec,) = host.opened.values()
    assert spec.previous_head_sha == first.head_sha


async def test_a_host_refusal_becomes_a_failed_outcome_with_its_reason() -> None:
    class Refusing:
        async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
            raise PublishRefused("branch_not_allowed", "nope")

    assert await _stage(Refusing()).run(_ctx(_OK)) == Failed(reason="branch_not_allowed")


async def test_a_host_answer_without_a_head_commit_fails() -> None:
    class NoSha:
        async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
            return MergeRequestRef(branch=spec.branch_name, number=3, url="u")

    assert await _stage(NoSha()).run(_ctx(_OK)) == Failed(reason="no_head_sha")


async def test_a_credential_in_the_plan_is_never_published() -> None:
    host = LocalMergeRequestHost()
    leaked = (
        PlanReady(plan="use key AKIAIOSFODNN7EXAMPLE and token ghp_" + "a" * 36, reproducible=True),
        *_OK[1:],
    )
    outcome = await _stage(host).run(_ctx(leaked))

    assert outcome == Failed(reason="secret_in_message")
    assert host.opened == {}


async def test_a_host_exception_other_than_a_refusal_propagates() -> None:
    class Broken:
        async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await _stage(Broken()).run(_ctx(_OK))


async def test_the_local_host_head_sha_follows_the_diff_and_it_cannot_merge() -> None:
    host = LocalMergeRequestHost()
    one = await host.open_or_update(MergeRequestSpec("w", "a/b", "main", "br", "t", "c", "b", diff="x"))
    other = await host.open_or_update(MergeRequestSpec("w", "a/b", "main", "br", "t", "c", "b", diff="y"))

    assert one.head_sha != other.head_sha
    assert one.number == other.number == 1
    assert not hasattr(host, "merge")
