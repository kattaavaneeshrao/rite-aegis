"""The reviewer stage: fresh context, read-only tools, and independence from the Coder's model."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.reviewer.models import CriterionCheck, FinishAction
from aegis_sdlc.agents.reviewer.stage import ReviewerNotIndependent, ReviewerStage
from aegis_sdlc.ai.loop import StageResult
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.pipeline.outcomes import Blockers, NoBlockers, PlanReady
from aegis_sdlc.services import step_log
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.planqa_helpers import LoopCall, Rig, ScriptedLoop, make_rig

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]
DIFF = "diff --git a/shop/total.py b/shop/total.py\n--- a/shop/total.py\n+++ b/shop/total.py\n@@ -1 +1 @@\n-a\n+b\n"


class _DiffTools(WorkspaceTools):
    diff_text = DIFF

    async def diff(self) -> str:
        return self.diff_text


class _Loop(ScriptedLoop):
    """The scripted loop, answering as a named model."""

    def __init__(self, model: str, *scripts: object) -> None:
        super().__init__(*scripts)  # type: ignore[arg-type]
        self.model = model

    async def run(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        result = await super().run(*args, **kwargs)
        return StageResult(
            stage=result.stage,
            status=result.status,
            reason=result.reason,
            finish=result.finish,
            model=self.model,
        )


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
async def rig(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    sandbox: FakeSandboxClient,
) -> Rig:
    return await make_rig(session_factory, settings, sandbox)


async def finish(call: LoopCall) -> None:
    review = FinishAction(
        decision="approve",
        summary="looks right",
        criteria=[
            CriterionCheck(criterion="total must include the last item", status="VERIFIED", evidence="diff")
        ],
    )
    assert await call.finish(review) is None


async def log_coder_model(rig: Rig, model: str, round_no: int = 1) -> None:
    async with rig.factory() as session, session.begin():
        await step_log.append(
            session,
            work_item_id=rig.item_id,
            stage=Stage.CODER.value,
            round=round_no,
            kind=StepKind.MODEL_CALL,
            input={},
            rationale="r",
            decision="reply",
            output={"model": model},
        )


def stage(rig: Rig, loop: _Loop) -> ReviewerStage:
    def factory(_: object) -> WorkspaceTools:
        return _DiffTools(rig.sandbox, rig.item_id, RepoPolicy())

    return ReviewerStage(loop, rig.factory, factory, rig.settings)


async def test_fresh_context_and_read_only_tools(rig: Rig) -> None:
    await log_coder_model(rig, "model-a")
    loop = _Loop("model-b", finish)
    outcome = await stage(rig, loop).run(rig.ctx(Stage.REVIEWER, PlanReady(plan="a plan", reproducible=True)))
    assert isinstance(outcome, NoBlockers)
    call = loop.calls[0]
    assert set(call.tools) == {"list_files", "view", "search"}
    labels = [b.label for b in call.prompts.context]
    assert labels == [
        "plan",
        "acceptance-check",
        "acceptance-criteria",
        "test-results",
        "scanner-notes",
        "diff",
    ]


async def test_refused_when_model_equals_coder_model(rig: Rig) -> None:
    await log_coder_model(rig, "model-a")
    with pytest.raises(ReviewerNotIndependent):
        await stage(rig, _Loop("model-a", finish)).run(rig.ctx(Stage.REVIEWER))


async def test_different_model_is_accepted(rig: Rig) -> None:
    await log_coder_model(rig, "model-a")
    outcome = await stage(rig, _Loop("model-b", finish)).run(rig.ctx(Stage.REVIEWER))
    assert isinstance(outcome, NoBlockers)


async def test_without_a_logged_coder_model_the_review_is_refused_before_it_runs(rig: Rig) -> None:
    # fail closed: independence cannot be shown, and no review run is spent finding that out
    loop = _Loop("model-b", finish)
    with pytest.raises(ReviewerNotIndependent):
        await stage(rig, loop).run(rig.ctx(Stage.REVIEWER))
    assert loop.calls == []


async def test_a_model_the_coder_used_in_an_earlier_round_is_refused(rig: Rig) -> None:
    await log_coder_model(rig, "model-a", round_no=1)
    await log_coder_model(rig, "model-c", round_no=2)
    with pytest.raises(ReviewerNotIndependent):
        await stage(rig, _Loop("model-a", finish)).run(rig.ctx(Stage.REVIEWER))


async def test_a_reviewer_whose_model_is_unknown_is_refused(rig: Rig) -> None:
    await log_coder_model(rig, "model-a")
    with pytest.raises(ReviewerNotIndependent):
        await stage(rig, _Loop("", finish)).run(rig.ctx(Stage.REVIEWER))


async def test_empty_diff_is_a_blocker_without_calling_the_model(rig: Rig) -> None:
    await log_coder_model(rig, "model-a")
    loop = _Loop("model-b")

    def factory(_: object) -> WorkspaceTools:
        tools = _DiffTools(rig.sandbox, rig.item_id, RepoPolicy())
        tools.diff_text = "  \n"
        return tools

    outcome = await ReviewerStage(loop, rig.factory, factory, rig.settings).run(rig.ctx(Stage.REVIEWER))
    assert isinstance(outcome, Blockers) and loop.calls == []
