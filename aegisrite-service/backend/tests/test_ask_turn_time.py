"""Ask Aegis with a slow model (Aegis v2 refinement): a question that needs several lookups used to
end with "no answer within 54 s", a lookup per model call and the answer left what remained.

A step may now ask for several independent lookups, run together; its `more: false` skips the
next decision; the answer's time is kept back; a failing lookup is the model's to hear about,
not the person's; a long call shows progress; and a turn that runs out of time still ends
with an answer made from what was found (marked partial), never with nothing."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from app.ai.gateway import Completion, Message, StreamUnavailable, Unavailable
from app.ask import steps as turn_module
from app.ask.map_tools import MAP_TOOLS
from app.ask.tools import TOOLS
from app.ask.turn import (
    MAP_SETUP,
    MAX_PARALLEL,
    OPERATE,
    WRITE_RESERVE_SECONDS,
    partial_answer,
    run_turn,
)


def step(
    action: str, *also: tuple[str, dict[str, Any]], more: bool | None = None, **arguments: Any
) -> Any:
    return {
        "action": action,
        "arguments": arguments,
        "answer": "",
        "also": [{"action": name, "arguments": args} for name, args in also],
        **({} if more is None else {"more": more}),
    }


def answer(text: str = "") -> dict[str, Any]:
    return {"action": "answer", "arguments": {}, "answer": text}


class ScriptedLLM:
    """The two calls a turn makes, scripted: `steps` are the decisions in order (a
    `Unavailable` is a model that did not answer), `pieces` what the answer streams (a
    `Unavailable` there is a stream that cannot be had), `delay` how long a decision takes."""

    def __init__(
        self,
        steps: list[Any],
        pieces: list[str] | Unavailable | None = None,
        *,
        delay: float = 0.0,
        cut_after: int | None = None,
    ) -> None:
        self.steps = list(steps)
        self.pieces = ["The answer ", "is here."] if pieces is None else pieces
        self.delay = delay
        self.cut_after = cut_after
        self.decisions: list[list[Message]] = []
        self.timeouts: list[float] = []

    async def complete_structured(
        self,
        task: str,
        messages: list[Message],
        schema: dict[str, Any],
        timeout: float,
        *,
        answer: bool = False,
    ) -> Completion | Unavailable:
        self.decisions.append(messages)
        self.timeouts.append(timeout)
        await asyncio.sleep(self.delay)
        if not self.steps:
            raise AssertionError("the turn asked for more decisions than were scripted")
        value = self.steps.pop(0)
        if isinstance(value, Unavailable):
            return value
        return Completion(value=value, model="scripted", attempts=1, latency_ms=0)

    async def stream_text(
        self, task: str, messages: list[Message], timeout: float
    ) -> AsyncIterator[str]:
        if isinstance(self.pieces, Unavailable):
            raise StreamUnavailable(self.pieces)
        for n, piece in enumerate(self.pieces):
            if self.cut_after is not None and n >= self.cut_after:
                raise StreamUnavailable(Unavailable("timeout", "no answer within 20 s"))
            yield piece


class Lookups:
    """Lookups that wait for each other when asked to: `together` makes each wait until that many
    have started, so a turn that runs them one after another would never finish."""

    def __init__(self, together: int = 1) -> None:
        self.together = together
        self.started: list[str] = []
        self.failing: dict[str, Exception] = {}
        self.slow: set[str] = set()
        self.gate = asyncio.Event()

    async def run(self, name: str, arguments: dict[str, Any], product: str, env: str) -> str:
        self.started.append(name)
        if len(self.started) >= self.together:
            self.gate.set()
        await self.gate.wait()
        if name in self.slow:
            await asyncio.sleep(30)
        if name in self.failing:
            raise self.failing[name]
        return f"{name} says: all quiet"


async def turn(
    llm: ScriptedLLM, tools: Lookups, *, max_steps: int = 4, seconds: float = 60, **more: Any
) -> list[dict[str, Any]]:
    return [
        e
        async for e in run_turn(
            llm,  # type: ignore[arg-type]
            tools,
            product="RITESYNC",
            environment="LOCAL_STACK",
            question="What happened with the last incidents and are any agents paused?",
            history=[],
            max_steps=max_steps,
            seconds=seconds,
            **more,
        )
    ]


def types(events: list[dict[str, Any]]) -> list[str]:
    return [e["type"] for e in events]


# --- the schema and the tools --------------------------------------------------------------


def test_a_step_may_name_more_lookups_and_say_it_is_all_they_need() -> None:
    for mode in (OPERATE, MAP_SETUP):
        properties = mode.schema["properties"]
        assert properties["also"]["maxItems"] == MAX_PARALLEL - 1
        assert properties["also"]["items"]["properties"]["action"]["enum"] == list(mode.tools)
        assert properties["more"] == {"type": "boolean"}
    # Only the first three (four in map setup) are required: a model that never uses `also` is fine.
    assert OPERATE.schema["required"] == ["action", "arguments", "answer"]
    assert MAP_SETUP.schema["required"] == ["action", "arguments", "answer", "proposals"]


def test_the_assistant_can_see_agents_and_recent_incidents() -> None:
    assert {"agents_status", "recent_incidents"} <= set(TOOLS)
    assert "agents_status" not in MAP_TOOLS


# --- lookups together ----------------------------------------------------------------------


async def test_lookups_named_together_run_together_and_more_false_skips_the_next_decision() -> None:
    llm = ScriptedLLM([step("recent_incidents", ("agents_status", {}), more=False, limit=3)])
    tools = Lookups(together=2)  # each waits for the other: one after another would hang
    events = await asyncio.wait_for(turn(llm, tools), timeout=5)
    assert types(events) == [
        "status",
        "tool",
        "tool",
        "status",
        "result",
        "result",
        "status",
        "delta",
        "delta",
        "answer",
    ]
    assert [e["tool"] for e in events if e["type"] == "tool"] == [
        "recent_incidents",
        "agents_status",
    ]
    assert events[-1] == {
        "type": "answer",
        "text": "The answer is here.",
        "tools": ["recent_incidents", "agents_status"],
    }
    assert len(llm.decisions) == 1  # no second decision: `more: false` went straight to writing
    # both lookups' answers are in what the model writes from (the next messages), once each
    assert sorted(tools.started) == ["agents_status", "recent_incidents"]


async def test_without_more_false_the_model_decides_again_with_every_answer_in_front_of_it() -> (
    None
):
    llm = ScriptedLLM([step("open_incidents", ("agents_status", {})), answer("Two things.")])
    events = await turn(llm, Lookups(together=2))
    assert events[-1]["type"] == "answer" and len(llm.decisions) == 2
    second = "\n".join(f"{m.data_label} {m.content}" for m in llm.decisions[1])
    assert "open_incidents({}) answered" in second and "agents_status({}) answered" in second


async def test_repeats_unknown_names_and_more_than_the_limit_are_dropped() -> None:
    wanted = [f"t{n}" for n in range(6)]
    names = dict.fromkeys(wanted, "x") | {"open_incidents": "x"}
    asked = turn_module.calls_of(
        {
            "action": "open_incidents",
            "arguments": {},
            "also": [
                {"action": "open_incidents", "arguments": {}},
                {"action": "nothing", "arguments": {}},
                *({"action": name, "arguments": {}} for name in wanted),
            ],
        },
        names,
    )
    assert len(asked) == MAX_PARALLEL
    assert asked[0] == ("open_incidents", {}) and asked[1] == ("t0", {})


# --- a lookup that fails, or is slow --------------------------------------------------------


async def test_a_failing_lookup_is_told_to_the_model_and_the_turn_goes_on() -> None:
    tools = Lookups(together=2)
    tools.failing["agents_status"] = RuntimeError("connection refused to the database")
    llm = ScriptedLLM([step("open_incidents", ("agents_status", {}), more=False)])
    events = await turn(llm, tools)
    assert events[-1]["type"] == "answer"
    results = {e["tool"]: e["summary"] for e in events if e["type"] == "result"}
    assert results["open_incidents"] == "open_incidents says: all quiet"
    assert "agents_status failed (RuntimeError)" in results["agents_status"]
    assert "connection refused" not in results["agents_status"]  # the error text stays inside


async def test_a_slow_lookup_is_stopped_and_the_others_still_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(turn_module, "TOOL_SECONDS", 0.05)
    tools = Lookups(together=2)
    tools.slow.add("table_freshness")
    llm = ScriptedLLM([step("open_incidents", ("table_freshness", {}), more=False)])
    events = await turn(llm, tools)
    results = {e["tool"]: e["summary"] for e in events if e["type"] == "result"}
    assert "took longer than 0.05 s" in results["table_freshness"]
    assert results["open_incidents"].endswith("all quiet")
    assert events[-1]["type"] == "answer"


# --- the answer's time ---------------------------------------------------------------------


async def test_the_answers_time_is_kept_back_so_a_turn_short_of_it_writes_at_once() -> None:
    llm = ScriptedLLM([step("open_incidents")])  # no `more`: but there is no time for another
    events = await turn(llm, Lookups(), seconds=WRITE_RESERVE_SECONDS - 5)
    assert len(llm.decisions) == 1
    assert events[-1]["type"] == "answer" and events[-1]["text"] == "The answer is here."


async def test_a_second_decision_is_given_only_what_is_left_after_the_answers_time() -> None:
    llm = ScriptedLLM([step("open_incidents"), answer("Done.")])
    await turn(llm, Lookups(), seconds=60)
    first, second = llm.timeouts
    assert first == pytest.approx(60, abs=1)
    assert second == pytest.approx(60 - WRITE_RESERVE_SECONDS, abs=1)


# --- running out of time -------------------------------------------------------------------


async def test_a_model_too_slow_to_write_gives_what_was_found_as_a_partial_answer() -> None:
    timed_out = Unavailable("timeout", "no answer within 54 s")
    llm = ScriptedLLM([step("open_incidents", ("agents_status", {}), more=False)], timed_out)
    events = await turn(llm, Lookups(together=2))
    final = events[-1]
    assert final["type"] == "answer" and final["partial"] is True
    assert final["tools"] == ["open_incidents", "agents_status"]
    assert "too slow" in final["text"] and "no answer within 54 s" in final["text"]
    assert "**open_incidents**\nopen_incidents says: all quiet" in final["text"]
    assert "**agents_status**" in final["text"]
    assert "error" not in types(events)


async def test_an_answer_cut_short_is_kept_and_marked() -> None:
    llm = ScriptedLLM([answer("A line.")], ["Two incidents ", "are open and "], cut_after=1)
    events = await turn(llm, Lookups())
    final = events[-1]
    assert final["type"] == "answer" and final["partial"] is True
    assert final["text"] == "Two incidents \n\n(The answer was cut short.)"


async def test_a_step_that_never_answers_after_lookups_still_ends_with_what_was_found() -> None:
    # Step 1 looks things up; step 2 times out: the lookups are written up, no error.
    llm = ScriptedLLM(
        [step("open_incidents"), Unavailable("timeout", "no answer within 30 s")],
        Unavailable("timeout", "no answer within 20 s"),
    )
    events = await turn(llm, Lookups())
    assert events[-1]["type"] == "answer" and events[-1]["partial"] is True
    assert "open_incidents says: all quiet" in events[-1]["text"]


async def test_nothing_found_and_no_answer_is_a_clear_error_that_says_what_to_do() -> None:
    llm = ScriptedLLM([Unavailable("timeout", "no answer within 54 s")])
    events = await turn(llm, Lookups())
    assert events[-1]["type"] == "error"
    assert "too slow" in events[-1]["text"] and "ask again" in events[-1]["text"]


def test_a_partial_answer_shortens_long_lookups_and_names_their_arguments() -> None:
    text = partial_answer(
        [("recent_incidents", {"limit": 3}, "x" * 2000), ("agents_status", {}, "")],
        "the model was too slow",
        "Two incidents were open.",
    )
    assert text.startswith("Two incidents were open.\n\nI couldn't write the whole answer")
    assert '**recent_incidents({"limit": 3})**' in text and "x" * 700 + " ..." in text
    assert "x" * 701 not in text and "**agents_status**" in text


# --- progress ------------------------------------------------------------------------------


async def test_a_slow_model_call_shows_it_is_still_working(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(turn_module, "PROGRESS_SECONDS", 0.05)
    llm = ScriptedLLM([answer("Done.")], delay=0.2)
    events = await turn(llm, Lookups())
    beats = [e["text"] for e in events if e["type"] == "status" and "Still" in e["text"]]
    assert beats and beats[0].startswith("Still thinking it over (")
    assert events[-1]["type"] == "answer"
