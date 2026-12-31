"""The Planner stage on the real database and fake sandbox, driven by a scripted loop."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.planner.stage import PlannerStage, RetryHistory, db_retry_history_source
from aegis_sdlc.ai.common import AgentGatewayError
from aegis_sdlc.ai.loop import StopStatus
from aegis_sdlc.ai.plan_qa_schemas import PlannerFinish
from aegis_sdlc.ai.work_context import WorkContext
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, Stage
from aegis_sdlc.models.tables import SubLedger, WorkItem
from aegis_sdlc.pipeline.outcomes import Failed, NeedsInfo, PlanReady, StageOutcome
from aegis_sdlc.services.outbox import emit
from tests.fakes.sandbox import FakeSandboxClient
from tests.planqa_helpers import LoopCall, Rig, ScriptedLoop, make_rig

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]
SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"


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


def plan(**update: object) -> PlannerFinish:
    data: dict[str, object] = {
        "outcome": "plan_ready",
        "classification": "defect",
        "root_cause": "the slice drops the last item",
        "acceptance_criteria": ["total includes the last item"],
        "steps": [{"file": "shop/total.py", "what": "sum all items"}],
        "affected_files": [{"path": "shop/total.py", "why": "the bug"}],
        "test_hint": "call compute_total with two items",
    }
    return PlannerFinish.model_validate({**data, **update})


def stage(rig: Rig, loop: ScriptedLoop, **kwargs: object) -> PlannerStage:
    return PlannerStage(loop, rig.sandbox, rig.factory, rig.tools, rig.settings, **kwargs)  # type: ignore[arg-type]


async def run(rig: Rig, *scripts: object, **kwargs: object) -> tuple[StageOutcome, ScriptedLoop]:
    loop = ScriptedLoop(*scripts)  # type: ignore[arg-type]
    return await stage(rig, loop, **kwargs).run(rig.ctx(Stage.PLANNER)), loop


async def finish_with(finish: PlannerFinish, call: LoopCall) -> None:
    assert await call.finish(finish) is None


async def test_plan_ready_carries_the_files_criteria_and_hint(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        assert (await call.use("view", path="shop/total.py")).text.startswith("[shop/total.py")
        await finish_with(plan(), call)

    outcome, loop = await run(rig, script)

    assert isinstance(outcome, PlanReady)
    assert outcome.affected_files == ["shop/total.py"]
    assert outcome.acceptance_criteria == ["total includes the last item"]
    assert outcome.test_hint == "call compute_total with two items"
    assert (
        "Root cause: the slice drops the last item" in outcome.plan
        and "shop/total.py (modify)" in outcome.plan
    )
    call = loop.calls[0]
    assert set(call.tools) == {"list_files", "view", "search", "kb_search"}  # read only: no propose_edits
    labels = [b.label for b in call.prompts.context]
    assert labels[0] == "approved-acceptance-check" and "repository-map" in labels
    repo_map = next(b for b in call.prompts.context if b.label == "repository-map")
    assert "def compute_total" in repo_map.text


@pytest.mark.parametrize(
    ("files", "needle"),
    [
        ([{"path": "shop/missing.py", "why": "x"}], "cannot modify"),
        ([{"path": "tests/test_cart.py", "why": "x"}], "may only add a new test file"),
        ([{"path": "tests/test_cart.py", "change": "create", "why": "x"}], "already exists"),
        ([{"path": "tests/helpers.py", "change": "create", "why": "x"}], "may only add a new test file"),
        ([{"path": "conftest.py", "change": "create", "why": "x"}], "test configuration"),
        ([{"path": ".github/workflows/ci.yml", "why": "x"}], "protected"),
        ([{"path": "../etc/passwd", "why": "x"}], "../etc/passwd"),
        ([{"path": "nodir/new.py", "change": "create", "why": "x"}], "does not exist"),
    ],
)
async def test_the_plan_file_list_is_vetted_and_the_model_may_correct_it(
    rig: Rig, files: list[dict[str, str]], needle: str
) -> None:
    async def script(call: LoopCall) -> None:
        problem = await call.finish(plan(affected_files=files))
        assert problem is not None and "rejected by the service" in problem and needle in problem
        await finish_with(plan(), call)

    outcome, _ = await run(rig, script)
    assert isinstance(outcome, PlanReady) and outcome.affected_files == ["shop/total.py"]


async def test_a_new_file_in_an_existing_directory_is_accepted(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        files = [{"path": "shop/discount.py", "change": "create", "why": "new helper"}]
        await finish_with(plan(affected_files=files), call)

    outcome, _ = await run(rig, script)
    assert isinstance(outcome, PlanReady) and outcome.affected_files == ["shop/discount.py"]


async def test_needs_info_and_failed_outcomes(rig: Rig) -> None:
    async def ask(call: LoopCall) -> None:
        await finish_with(PlannerFinish(outcome="needs_info", question="Which currency?"), call)

    async def fail(call: LoopCall) -> None:
        await finish_with(PlannerFinish(outcome="failed", reason=f"leaked {SECRET}"), call)

    asked, _ = await run(rig, ask)
    failed, _ = await run(rig, fail)
    assert asked == NeedsInfo(question="Which currency?")
    assert isinstance(failed, Failed) and SECRET not in failed.reason


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("max_steps", "planner_budget_exhausted"),
        ("max_tokens", "planner_budget_exhausted"),
        ("stuck", "planner_stuck"),
    ],
)
async def test_a_run_that_does_not_finish_fails(rig: Rig, status: StopStatus, reason: str) -> None:
    async def script(call: LoopCall) -> None:
        call.stop = status

    outcome, _ = await run(rig, script)
    assert outcome == Failed(reason=reason)


async def test_gateway_failure_raises(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        call.stop = "llm_error"

    with pytest.raises(AgentGatewayError):
        await run(rig, script)


class BrokenContext:
    async def fetch(self, item: object) -> WorkContext | None:
        raise RuntimeError("aegis down")


class GivenContext:
    async def fetch(self, item: object) -> WorkContext | None:
        return WorkContext(incident="INC-1 crash in shop/cart.py", diagnosis="compute_total drops one")


async def test_missing_context_does_not_stop_the_planner(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        await finish_with(plan(), call)

    outcome, loop = await run(rig, script, context_source=BrokenContext())
    assert isinstance(outcome, PlanReady)
    assert "incident" not in [b.label for b in loop.calls[0].prompts.context]


async def test_context_blocks_and_hints_reach_the_prompt(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        await finish_with(plan(), call)

    _, loop = await run(rig, script, context_source=GivenContext())
    blocks = {b.label: b.text for b in loop.calls[0].prompts.context}
    assert "crash in shop/cart.py" in blocks["incident"] and "diagnosis" in blocks
    assert blocks["repository-map"].index("shop/cart.py:") < blocks["repository-map"].index(
        "tests/test_cart.py:"
    )


async def test_the_plan_text_is_redacted_and_capped(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        await finish_with(plan(root_cause=f"key {SECRET} " + "x" * 3900, risks=["r" * 500] * 10), call)

    outcome, _ = await run(rig, script)
    assert isinstance(outcome, PlanReady) and SECRET not in outcome.plan and len(outcome.plan) <= 8000


async def test_a_new_test_file_is_accepted(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        files = [
            {"path": "tests/test_total_last_item.py", "change": "create", "why": "regression test"},
            {"path": "shop/total.py", "why": "the bug"},
        ]
        await finish_with(plan(affected_files=files), call)

    outcome, _ = await run(rig, script)
    assert isinstance(outcome, PlanReady)
    assert outcome.affected_files == ["tests/test_total_last_item.py", "shop/total.py"]


async def test_a_retry_reads_the_sub_ledger_and_the_post_qa_failure_from_the_database(
    rig: Rig, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session, session.begin():
        item = await session.get(WorkItem, rig.item_id)
        assert item is not None
        ledger = {"incident_key": "INC-1", "attempts": [{"round": 1, "final_status": "PR_OPEN"}]}
        session.add(SubLedger(incident_key="INC-1", client_id=item.client_id, data=ledger, status="open"))
        await emit(
            session,
            item,
            EventType.POST_QA_FAILED,
            {"round": 2, "details": "the total is still short on /cart/1"},
        )

    async def script(call: LoopCall) -> None:
        await finish_with(plan(), call)

    loop = ScriptedLoop(script)
    outcome = await stage(rig, loop).run(replace(rig.ctx(Stage.PLANNER), round=2))

    assert isinstance(outcome, PlanReady)
    blocks = {b.label: b.text for b in loop.calls[0].prompts.context}
    assert '"final_status": "PR_OPEN"' in blocks["sub-ledger"]
    assert "still short on /cart/1" in blocks["post-qa-failure"]
    assert "retry" in loop.calls[0].prompts.task


async def test_the_history_source_reads_nothing_for_an_item_that_was_never_retried(
    rig: Rig, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    read = await db_retry_history_source(session_factory)(rig.ctx(Stage.PLANNER))

    assert read == RetryHistory()
