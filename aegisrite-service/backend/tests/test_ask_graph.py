"""The Ask Aegis turn as a LangGraph graph (decide <-> tools -> write), on a fake model.

No database. The model is the stub provider answering in order: one reply per decision, then one
per answer written.
"""

from typing import Any

from app.ai import LLMGateway
from app.ai.models import stand_in
from app.ai.providers import StubProvider
from app.ask.graph import build_graph, run_turn
from app.ask.steps import OPERATE


class Lookups:
    def __init__(self) -> None:
        self.ran: list[tuple[str, dict[str, Any]]] = []

    async def run(
        self, name: str, arguments: dict[str, Any], product: str, environment: str
    ) -> str:
        self.ran.append((name, arguments))
        return f"{name} says: two incidents open\nsecond line"


def asked(provider: StubProvider, tools: Lookups, *, max_steps: int = 3) -> Any:
    llm = LLMGateway(stand_in().config, provider=provider)
    return run_turn(
        llm,
        tools,
        product="RITESYNC",
        environment="LOCAL_STACK",
        question="What is open?",
        history=[],
        max_steps=max_steps,
        seconds=20,
    )


async def turn(replies: list[Any], tools: Lookups, *, max_steps: int = 3) -> list[dict[str, Any]]:
    return [e async for e in asked(StubProvider(replies=replies), tools, max_steps=max_steps)]


def step(action: str, **more: Any) -> dict[str, Any]:
    return {"action": action, "arguments": {}, "answer": "", **more}


def test_the_graph_has_the_decide_tools_write_shape() -> None:
    llm = LLMGateway(stand_in().config, provider=StubProvider())
    graph = build_graph(
        llm,
        Lookups(),
        lambda event: None,
        product="P",
        environment="E",
        question="q",
        history=[],
        max_steps=2,
        deadline=1e12,
        started=0.0,
        mode=OPERATE,
        check=None,
        asker="",
    )
    drawn = graph.get_graph()
    assert {"decide", "tools", "write"} <= set(drawn.nodes)
    edges = {(e.source, e.target) for e in drawn.edges}
    assert ("tools", "decide") in edges and ("decide", "tools") in edges
    assert ("decide", "write") in edges


async def test_a_lookup_then_the_answer_written_from_it() -> None:
    tools = Lookups()
    events = await turn([step("open_incidents", more=False)], tools)
    assert tools.ran == [("open_incidents", {})]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "status" and kinds.count("tool") == 1 and kinds.count("result") == 1
    summary = events[kinds.index("result")]["summary"]
    assert summary == "open_incidents says: two incidents open (+1 more)"
    # The stand-in cannot write the answer, so it is made from what the lookup found (partial).
    last = events[-1]
    assert last["type"] == "answer" and last["tools"] == ["open_incidents"]
    assert "open_incidents says" in last["text"]
    assert kinds.count("answer") == 1 and "error" not in kinds


async def test_a_direct_answer_makes_no_lookup() -> None:
    tools = Lookups()
    events = await turn([step("answer", answer="Nothing is open.")], tools)
    assert tools.ran == []
    assert events[-1] == {
        "type": "answer",
        "text": "Nothing is open.",
        "tools": [],
        "partial": True,
    }


async def test_no_answer_within_the_steps_allowed_is_an_error() -> None:
    tools = Lookups()
    # No steps are allowed and the model still asks for a lookup: nothing was found to write from.
    events = await turn([step("open_incidents")], tools, max_steps=0)
    assert tools.ran == []
    assert events[-1] == {"type": "error", "text": "No answer within the steps allowed"}


async def test_stopping_the_stream_early_stops_the_graph() -> None:
    tools = Lookups()
    stream = asked(StubProvider(replies=[step("open_incidents")]), tools)
    first = await anext(stream)
    assert first["type"] == "status"
    await stream.aclose()  # must not hang or raise
