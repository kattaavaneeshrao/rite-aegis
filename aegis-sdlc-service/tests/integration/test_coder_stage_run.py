"""CoderStage.run end to end on the real database and fake sandbox, driven by a scripted loop and a fake tester."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import replace

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.coder.stage import MAX_TEST_RUNS, CoderFinish, CoderStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.models.tables import StepLogRow
from aegis_sdlc.pipeline.base import PreviousOutcome, StageContext
from aegis_sdlc.pipeline.outcomes import (
    CannotRun,
    ChangeReady,
    Failed,
    NeedsInfo,
    Passed,
    PlanReady,
    StageOutcome,
    TestsFailed,
    TestWritten,
)
from aegis_sdlc.workspace.models import CreateEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.planqa_helpers import TREE, LoopCall, Rig, ScriptedLoop, make_rig
from tests.workspace.conftest import MemoryRevisions

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

FIX = (
    "shop/total.py\n<<<<<<< SEARCH\n    return sum(i.price for i in items[:-1])\n=======\n"
    "    return sum(i.price for i in items)\n>>>>>>> REPLACE\n"
)
TEST_EDIT = (
    "tests/test_other.py\n<<<<<<< SEARCH\ndef test_other():\n    assert True\n=======\n"
    "def test_other():\n    assert False\n>>>>>>> REPLACE\n"
)
QA_TEST = "tests/test_qa_total.py"
TREE2 = {**TREE, "tests/test_other.py": "def test_other():\n    assert True\n"}
Script = Callable[[LoopCall], Awaitable[None]]


class FakeTests:
    """A tester that returns the scripted outcomes in order (the last one repeats)."""

    def __init__(self, *outcomes: StageOutcome) -> None:
        self.outcomes = list(outcomes)
        self.runs = 0

    async def run_tests(self, ctx: StageContext) -> StageOutcome:
        self.runs += 1
        return self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]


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
    made = await make_rig(session_factory, settings, sandbox, TREE2)
    qa = WorkspaceTools(sandbox, made.item_id, RepoPolicy())
    qa_text = "def test_total():\n    assert False\n"
    result = await qa.propose([CreateEdit(path=QA_TEST, content=qa_text)], scope="qa")
    assert result.ok, result.findings
    return made


def context(rig: Rig) -> StageContext:
    plan = PlanReady(
        plan="fix total",
        reproducible=True,
        affected_files=["shop/total.py", "tests/test_other.py"],
    )
    ctx = rig.ctx(Stage.CODER, plan)
    written = PreviousOutcome(Stage.QA, 1, TestWritten(test_files=["tests/test_qa_total.py"]))
    return replace(ctx, previous_outcomes=(*ctx.previous_outcomes, written))


async def run(
    rig: Rig, tests: FakeTests, script: Script
) -> tuple[StageOutcome, ScriptedLoop, MemoryRevisions]:
    store = MemoryRevisions()
    loop = ScriptedLoop(script)

    def factory(_wid: object, _round: int, carried: Sequence[str]) -> WorkspaceTools:
        return WorkspaceTools(rig.sandbox, rig.item_id, RepoPolicy(), store, carried)

    stage = CoderStage(loop, factory, tests, rig.factory, rig.settings)
    return await stage.run(context(rig)), loop, store


async def test_fix_then_green_tests_finish_as_change_ready(rig: Rig) -> None:
    tests = FakeTests(Passed(summary="3 passed"))

    async def script(call: LoopCall) -> None:
        assert {"edit", "run_tests", "view"} <= set(call.tools)
        early = await call.finish(CoderFinish(outcome="change_ready", summary="x"))
        assert early is not None and "no accepted change" in early
        assert "Nothing to test" in (await call.use("run_tests")).text
        assert "Edit accepted" in (await call.use("edit", blocks=FIX, summary="sum all")).text
        problem = await call.finish(CoderFinish(outcome="change_ready", summary="done"))
        assert problem is not None and "run the tests" in problem
        assert "Tests passed. 3 passed" in (await call.use("run_tests")).text
        assert await call.finish(CoderFinish(outcome="change_ready", summary="fixed the slice")) is None

    outcome, _, store = await run(rig, tests, script)

    assert isinstance(outcome, ChangeReady) and outcome.files == ["shop/total.py"]
    assert outcome.summary == "fixed the slice" and tests.runs == 1
    assert len(store.records) == 1 and "+    return sum(i.price for i in items)" in store.records[0].diff


async def test_a_failed_run_is_reported_asked_to_fix_once_then_noted_on_the_summary(rig: Rig) -> None:
    tests = FakeTests(TestsFailed(new_failures=["shop::test_a"], summary="1 failed"))

    async def script(call: LoopCall) -> None:
        await call.use("edit", blocks=FIX, summary="try")
        text = (await call.use("run_tests")).text
        assert "Tests failed: 1 failed" in text and "shop::test_a" in text
        finish = CoderFinish(outcome="change_ready", summary="gave up")
        problem = await call.finish(finish)
        assert problem is not None and "failed; fix it" in problem
        # the nudge is only given once for a failed run? it is repeated until the budget is spent
        while await call.finish(finish) is not None:
            await call.use("run_tests")

    outcome, _, _ = await run(rig, tests, script)

    assert isinstance(outcome, ChangeReady)
    assert outcome.summary.endswith("(the last test run in the Coder stage failed)")


async def test_test_run_budget_is_enforced(rig: Rig) -> None:
    tests = FakeTests(TestsFailed(new_failures=[], summary="red"))

    async def script(call: LoopCall) -> None:
        await call.use("edit", blocks=FIX, summary="try")
        for _ in range(MAX_TEST_RUNS):
            assert "Tests failed" in (await call.use("run_tests")).text
        refused = await call.use("run_tests")
        assert refused.refused and "budget is spent" in refused.text
        assert await call.finish(CoderFinish(outcome="change_ready", summary="s")) is None

    outcome, _, _ = await run(rig, tests, script)

    assert tests.runs == MAX_TEST_RUNS
    assert isinstance(outcome, ChangeReady) and "failed" in outcome.summary


async def test_an_edit_outside_the_plan_is_an_observation_that_uses_no_state(rig: Rig) -> None:
    tests = FakeTests(Passed(summary="ok"))
    other = (
        "shop/cart.py\n<<<<<<< SEARCH\n    return compute_total(c)\n=======\n"
        "    return compute_total(c) or 0\n>>>>>>> REPLACE\n"
    )

    async def script(call: LoopCall) -> None:
        refused = await call.use("edit", blocks=other)
        assert refused.refused and "Edit not applied" in refused.text
        problem = await call.finish(CoderFinish(outcome="change_ready", summary="s"))
        assert problem is not None and "no accepted change" in problem

    outcome, _, store = await run(rig, tests, script)

    assert outcome == Failed(reason="coder_no_change") and not store.records


async def test_a_second_edit_makes_the_tests_stale_again(rig: Rig) -> None:
    tests = FakeTests(Passed(summary="ok"))
    again = (
        "shop/total.py\n<<<<<<< SEARCH\n    return sum(i.price for i in items)\n=======\n"
        "    return sum(i.price for i in items) or 0\n>>>>>>> REPLACE\n"
    )

    async def script(call: LoopCall) -> None:
        await call.use("edit", blocks=FIX, summary="one")
        await call.use("run_tests")
        assert "Edit accepted" in (await call.use("edit", blocks=again, summary="two")).text
        problem = await call.finish(CoderFinish(outcome="change_ready", summary="s"))
        assert problem is not None and "run the tests" in problem
        await call.use("run_tests")
        assert await call.finish(CoderFinish(outcome="change_ready", summary="s")) is None

    outcome, _, store = await run(rig, tests, script)

    assert isinstance(outcome, ChangeReady) and tests.runs == 2 and len(store.records) == 2


async def test_repeated_out_of_scope_edit_forces_needs_info(rig: Rig) -> None:
    tests = FakeTests(Passed(summary="ok"))

    async def script(call: LoopCall) -> None:
        await call.use("edit", blocks=FIX, summary="fix")
        first = await call.use("edit", blocks=TEST_EDIT, summary="change the test")
        assert first.refused and "Edit refused, nothing changed" in first.text
        second = await call.use("edit", blocks=TEST_EDIT, summary="again")
        assert second.refused and "out of scope" in second.text and "needs_info" in second.text
        problem = await call.finish(CoderFinish(outcome="change_ready", summary="s"))
        assert problem is not None and "needs_info" in problem and "tests/test_other.py" in problem
        assert await call.finish(CoderFinish(outcome="needs_info", question="may I edit the test?")) is None

    outcome, _, store = await run(rig, tests, script)

    assert outcome == NeedsInfo(question="may I edit the test?")
    assert len(store.records) == 1  # only the accepted fix was recorded


async def test_cannot_run_tests_forces_the_question(rig: Rig) -> None:
    tests = FakeTests(CannotRun(question="which image should the tests use?"))

    async def script(call: LoopCall) -> None:
        await call.use("edit", blocks=FIX)
        result = await call.use("run_tests")
        assert result.refused and "which image" in result.text
        problem = await call.finish(CoderFinish(outcome="change_ready", summary="s"))
        assert problem is not None and "which image should the tests use?" in problem
        assert await call.finish(CoderFinish(outcome="needs_info", question="which image?")) is None

    outcome, _, _ = await run(rig, tests, script)

    assert outcome == NeedsInfo(question="which image?")


async def test_no_edit_and_no_finish_is_coder_no_change(rig: Rig) -> None:
    async def idle(call: LoopCall) -> None:
        return None

    outcome, _, _ = await run(rig, FakeTests(Passed(summary="x")), idle)

    assert outcome == Failed(reason="coder_no_change")


async def test_budget_stop_after_an_accepted_edit_returns_the_change(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        await call.use("edit", blocks=FIX, summary="the fix")
        await call.use("run_tests")

    outcome, _, _ = await run(rig, FakeTests(Passed(summary="ok")), script)

    assert isinstance(outcome, ChangeReady) and outcome.files == ["shop/total.py"]
    assert "Stopped by a budget" in outcome.summary and "passed" in outcome.summary


async def test_a_bad_block_and_an_empty_edit_are_observations_that_change_nothing(rig: Rig) -> None:
    bad = FIX.replace("items[:-1]", "nothing_like_it")

    async def script(call: LoopCall) -> None:
        refused = await call.use("edit", blocks=bad)
        assert refused.refused and "Edit not applied" in refused.text
        empty = await call.use("edit")
        assert empty.refused and "no SEARCH/REPLACE block" in empty.text

    outcome, _, store = await run(rig, FakeTests(Passed(summary="x")), script)

    assert outcome == Failed(reason="coder_no_change") and not store.records


async def test_the_step_log_records_the_prompt_version_and_allowed_paths(rig: Rig) -> None:
    async def script(call: LoopCall) -> None:
        labels = {b.label for b in call.prompts.context}
        assert {"approved-acceptance-check", "plan", "qa-test-files"} <= labels

    await run(rig, FakeTests(Passed(summary="x")), script)

    async with rig.factory() as session:
        rows = (
            (
                await session.execute(
                    sa.select(StepLogRow).where(
                        StepLogRow.work_item_id == rig.item_id, StepLogRow.decision == "prompt"
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    data = rows[0].input
    assert isinstance(data, dict)
    assert data["carried_tests"] == ["tests/test_qa_total.py"]
    assert data["allowed_paths"] == ["shop/total.py", "tests/test_other.py"]
