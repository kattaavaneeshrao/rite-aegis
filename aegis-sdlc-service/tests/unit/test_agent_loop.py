"""The shared agent turn loop: one JSON action per turn, budgets, stop reasons, resume, finish_check."""

from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from aegis_sdlc.ai.loop import Checkpoint, run_stage
from aegis_sdlc.ai.scaffold import StagePrompts
from aegis_sdlc.ai.tools import ToolResult, ToolSpec
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.errors import LLMError, LLMRateLimited, LLMTimeout, LLMUnavailable
from tests.agent_helpers import Done, ScriptedLLM, act, context, echo_tool, runtime

PROMPTS = StagePrompts(system="sys", task="task")


async def test_finish_on_second_step() -> None:
    llm = ScriptedLLM([act("echo", text="a"), act("finish", summary="ok")])
    rt, sink = runtime(llm)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.finished and res.finish == Done(summary="ok")
    assert res.steps == 2 and res.model == "m1"
    assert llm.calls[0][0] == "sdlc_planner" and llm.calls[0][2] == "INC-1"
    assert sink.entries[0].decision == "stage_start" and sink.entries[-1].decision == "stage_finished"


async def test_max_steps() -> None:
    llm = ScriptedLLM([act("echo", text=str(i)) for i in range(5)])
    rt, _ = runtime(llm, max_steps=3)
    res = await run_stage(Stage.CODER, context(), [echo_tool()], PROMPTS, Done, rt)
    # 3 steps, then the one forced turn that can only finish (the script echoes again, so it still stops)
    assert res.status == "max_steps" and res.steps == 4 and res.finish is None


async def test_max_tokens() -> None:
    llm = ScriptedLLM([act("echo", text=str(i)) for i in range(5)])
    llm.tokens = (60, 50)
    rt, _ = runtime(llm, max_tokens=100)
    res = await run_stage(Stage.QA, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "max_tokens" and res.steps == 1


async def test_max_seconds() -> None:
    llm = ScriptedLLM([act("echo")])
    rt, _ = runtime(llm, max_seconds=0.5)
    res = await run_stage(Stage.QA, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "max_seconds" and res.steps == 0


async def test_format_errors_in_a_row_stop() -> None:
    llm = ScriptedLLM(["junk", {"tool": "nope"}, act("echo", text=1), act("echo", text=2)])
    rt, _ = runtime(llm, max_format_errors=3)
    res = await run_stage(Stage.REVIEWER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "format_errors" and res.format_errors == 3


async def test_format_error_counter_resets_after_good_step() -> None:
    llm = ScriptedLLM(["junk", act("echo", text="a"), "junk", act("finish", summary="s")])
    rt, _ = runtime(llm, max_format_errors=2)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.finished and res.format_errors == 2


async def test_refused_edit_is_an_observation_not_an_end() -> None:
    llm = ScriptedLLM([act("echo", text="x"), act("finish", summary="s")])
    rt, sink = runtime(llm)
    res = await run_stage(Stage.CODER, context(), [echo_tool(refuse=True)], PROMPTS, Done, rt)
    assert res.finished and res.refusals == 1
    assert any(e.decision == "refused" and e.output["refused"] is True for e in sink.entries)


async def test_refusals_in_a_row_stop() -> None:
    llm = ScriptedLLM([act("echo", text=str(i)) for i in range(5)])
    rt, _ = runtime(llm, max_refusals=3)
    res = await run_stage(Stage.CODER, context(), [echo_tool(refuse=True)], PROMPTS, Done, rt)
    assert res.status == "refusals" and res.refusals == 3


async def test_stuck_on_repeated_action() -> None:
    llm = ScriptedLLM([act("echo", text="same") for _ in range(10)])
    rt, _ = runtime(llm, max_repeats=3)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "stuck"


@pytest.mark.parametrize("error", [LLMUnavailable("no_model"), LLMTimeout()])
async def test_llm_error_ends_run_without_raising(error: LLMError) -> None:
    llm = ScriptedLLM([act("echo", text="a"), error])
    rt, sink = runtime(llm)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "llm_error" and res.reason.startswith("llm_") and res.steps == 1
    assert sink.entries[-1].decision == "stage_llm_error"


async def test_finish_check_rejection_goes_back_to_model() -> None:
    llm = ScriptedLLM([act("finish", summary="bad"), act("finish", summary="good")])
    rt, _ = runtime(llm)

    async def check(done: Done) -> str | None:
        return "summary must be good" if done.summary != "good" else None

    res = await run_stage(Stage.QA, context(), [], PROMPTS, Done, rt, finish_check=check)
    assert res.finished and res.finish == Done(summary="good") and res.refusals == 1
    assert "summary must be good" in "".join(m.content for m in llm.calls[1][1])


async def test_bad_finish_args_are_a_format_error() -> None:
    llm = ScriptedLLM([act("finish"), act("finish", summary="s")])
    rt, _ = runtime(llm)
    res = await run_stage(Stage.QA, context(), [], PROMPTS, Done, rt)
    assert res.finished and res.format_errors == 1


async def test_resume_continues_step_numbers_and_shows_history() -> None:
    llm = ScriptedLLM([act("finish", summary="s")])
    rt, _ = runtime(llm, max_steps=10)
    res = await run_stage(
        Stage.CODER,
        context(),
        [echo_tool()],
        PROMPTS,
        Done,
        rt,
        resume=Checkpoint(lines=("step 1: did a thing",), steps=1),
    )
    assert res.steps == 2 and "did a thing" in "".join(m.content for m in llm.calls[0][1])
    assert res.checkpoint.steps == 2 and res.checkpoint.lines[0] == "step 1: did a thing"


async def test_resume_counts_against_step_budget() -> None:
    llm = ScriptedLLM([act("echo")])
    rt, _ = runtime(llm, max_steps=1)
    res = await run_stage(Stage.CODER, context(), [echo_tool()], PROMPTS, Done, rt, resume=Checkpoint((), 1))
    assert res.status == "max_steps" and not llm.calls


async def test_invalid_tool_sets_and_stage() -> None:
    rt, _ = runtime(ScriptedLLM([]))
    with pytest.raises(ValueError):
        await run_stage(Stage.PLANNER, context(), [echo_tool(), echo_tool()], PROMPTS, Done, rt)
    with pytest.raises(ValueError):
        await run_stage(Stage.TESTER, context(), [], PROMPTS, Done, rt)


async def test_secret_in_observation_is_redacted_in_history() -> None:
    secret = "ghp_" + "a" * 36
    llm = ScriptedLLM([act("echo", text=secret), act("finish", summary="s")])
    rt, _ = runtime(llm)
    await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert secret not in "".join(m.content for m in llm.calls[1][1])


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The loop's sleeps, recorded instead of slept."""
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr("aegis_sdlc.ai.loop.asyncio.sleep", fake_sleep)
    return slept


async def test_a_rate_limit_is_waited_out_and_the_stage_goes_on(waits: list[float]) -> None:
    llm = ScriptedLLM([act("echo", text="a"), LLMRateLimited(7), act("finish", summary="ok")])
    rt, sink = runtime(llm)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "finished" and waits == [7]
    assert any(
        e.decision == "llm_rate_limited" and "trying again in 7 s" in e.rationale for e in sink.entries
    )


async def test_a_rate_limit_without_retry_after_waits_a_default(waits: list[float]) -> None:
    llm = ScriptedLLM([LLMRateLimited(None), act("finish", summary="ok")])
    rt, _ = runtime(llm)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "finished" and waits == [5.0]


async def test_more_than_three_rate_limits_end_the_stage(waits: list[float]) -> None:
    llm = ScriptedLLM([LLMRateLimited(1)] * 4 + [act("finish", summary="ok")])
    rt, _ = runtime(llm)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "llm_error" and waits == [1, 1, 1]


async def test_a_wait_that_does_not_fit_in_the_time_left_ends_the_stage(waits: list[float]) -> None:
    llm = ScriptedLLM([LLMRateLimited(50), act("finish", summary="ok")])
    rt, _ = runtime(llm, max_seconds=20)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "llm_error" and waits == []


async def test_a_timeout_is_not_retried(waits: list[float]) -> None:
    # the model may still be working on the first call: asking again could run it twice
    llm = ScriptedLLM([LLMTimeout(), act("finish", summary="ok")])
    rt, _ = runtime(llm)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "llm_error" and waits == []


class _SearchLike(BaseModel):
    pattern: str
    fixed: bool = False


async def test_bad_arguments_come_back_with_the_tools_signature() -> None:
    # seen live: the Reviewer sent `search` a `path` and no `pattern`, five times; the error must say what it takes
    async def handler(_args: _SearchLike) -> ToolResult:
        return ToolResult("found")

    tool = ToolSpec("search", "searches", _SearchLike, handler)
    llm = ScriptedLLM([act("search", path="."), act("finish", summary="ok")])
    rt, sink = runtime(llm)
    res = await run_stage(Stage.REVIEWER, context(), [tool], PROMPTS, Done, rt)
    assert res.status == "finished"
    observation = next(str(e.output.get("observation", "")) for e in sink.entries if e.decision == "format")
    assert "pattern: Field required" in observation
    assert "It takes: pattern (required), fixed." in observation
    assert "Not arguments of it: path." in observation


async def test_the_last_steps_say_it_is_time_to_finish() -> None:
    # seen live: a Reviewer that had checked everything kept looking until the step budget ran out
    script: list[JsonValue | LLMError] = [act("echo", text=str(i)) for i in range(4)]
    llm = ScriptedLLM([*script, act("finish", summary="ok")])
    rt, _ = runtime(llm, max_steps=6)
    res = await run_stage(Stage.REVIEWER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "finished"
    last = [call[1][-1].content for call in llm.calls]
    assert "Only" not in last[0] and "Only" not in last[2]
    assert "Only 3 step(s) left" in last[3] and "Only 2 step(s) left" in last[4]


async def test_a_stuck_model_gets_one_turn_that_can_only_finish() -> None:
    # seen live: the Reviewer said it had verified everything and then viewed the same file until it was stuck
    script: list[JsonValue | LLMError] = [act("echo", text="same") for _ in range(4)]
    llm = ScriptedLLM([*script, act("finish", summary="done after all")])
    rt, sink = runtime(llm, max_repeats=3)
    res = await run_stage(Stage.REVIEWER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "finished" and res.finish is not None and res.finish.summary == "done after all"
    assert any(e.decision == "finish_forced" for e in sink.entries)
    last_schema = json.dumps(llm.schemas[-1])
    assert '"const": "finish"' in last_schema and '"const": "echo"' not in last_schema
    assert "You must finish now" in llm.calls[-1][1][-1].content


async def test_the_forced_turn_comes_once_and_a_model_that_still_does_not_finish_stops() -> None:
    script: list[JsonValue | LLMError] = [act("echo", text="same") for _ in range(6)]
    llm = ScriptedLLM(script)
    rt, sink = runtime(llm, max_repeats=3)
    res = await run_stage(Stage.REVIEWER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "stuck"
    assert sum(e.decision == "finish_forced" for e in sink.entries) == 1


async def test_running_out_of_steps_also_gets_the_forced_turn() -> None:
    script: list[JsonValue | LLMError] = [act("echo", text=str(i)) for i in range(3)]
    llm = ScriptedLLM([*script, act("finish", summary="ok")])
    rt, _ = runtime(llm, max_steps=3)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "finished"


async def test_the_time_budget_gets_no_forced_turn() -> None:
    llm = ScriptedLLM([act("finish", summary="never asked")])
    rt, _ = runtime(llm, max_seconds=0.5)
    res = await run_stage(Stage.PLANNER, context(), [echo_tool()], PROMPTS, Done, rt)
    assert res.status == "max_seconds" and llm.calls == []
