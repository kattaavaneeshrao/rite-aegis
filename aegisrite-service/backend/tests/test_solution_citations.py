"""Diagnose cites only the passages it was given: the ids the facts list, the retry messages that
name the allowed set, and the per-call schema that makes anything else impossible to write."""

import time
from typing import Any

from jsonschema import Draft202012Validator

from app.ai.gateway import LLMGateway
from app.ai.providers import StubProvider
from app.solution.context import SolutionContext
from app.solution.draft import (
    DRAFT_SCHEMA,
    EXPLAIN_SCHEMA,
    EXPLAIN_TASK,
    STUB_RESPONDERS,
    build_explain_messages,
    chat_schema,
    draft_schema,
    explain_schema,
    stub_explain,
)
from app.solution.graph import build_graph
from app.solution.validate import validate_draft
from tests.test_solution_graph import CONFIG, draft, explained, f04, unknown

STALLED = [{"cause": "It stalled.", "evidence": ["w1"]}]


def valid(schema: dict[str, Any], value: dict[str, Any]) -> bool:
    return Draft202012Validator(schema).is_valid(value)


def failed(context: SolutionContext, **changes: Any) -> str:
    checked = validate_draft(explained(**changes), context, min_citations=2)
    assert checked.error is not None
    return checked.error


# --- the facts list the allowed line ids --------------------------------------------------------


def test_the_facts_list_the_line_ids_the_model_may_point_at() -> None:
    context = unknown()
    context.evidence = ["first", "second"]
    assert context.facts()["line_ids"] == ["e1", "e2"]  # no window read: no w ids
    context.window = ["a", "b"]
    assert context.facts()["line_ids"] == ["e1", "e2", "w1", "w2"]
    assert "line_ids" not in context.facts(lines=False)


def test_line_ids_read_in_order_past_nine() -> None:
    context = unknown()
    context.evidence = [str(n) for n in range(11)]
    assert context.facts()["line_ids"][-2:] == ["e10", "e11"]
    context.evidence = []
    assert context.facts()["line_ids"] == []


def test_the_facts_list_the_citation_ids_empty_when_nothing_was_retrieved() -> None:
    assert unknown().facts()["citation_ids"] == []
    assert f04().facts()["citation_ids"] == ["c1", "c2"]


# --- the retry messages state the allowed set ---------------------------------------------------


def test_a_citation_with_no_passages_says_to_give_none() -> None:
    error = failed(unknown(), citations=["e1"])
    assert "citations ['e1'] are not passages you were given" in error
    assert "there are no passages, so give citations: []" in error
    assert "line ids like e1 and w1 go only in likely_causes[].evidence" in error
    guessed = failed(unknown(), citations=["c1"])
    assert "give citations: []" in guessed
    assert "line ids" not in guessed


def test_a_citation_with_passages_lists_the_valid_ids() -> None:
    checked = validate_draft(draft(citations=["c1", "c7"]), f04(), min_citations=2)
    assert checked.error is not None
    assert "the only valid citation ids are ['c1', 'c2']" in checked.error


def test_a_line_id_that_was_not_given_lists_the_valid_ones() -> None:
    context = unknown()
    context.window = ["09:00 stalled"]
    error = failed(context, likely_causes=[{"cause": "It stalled.", "evidence": ["w3"]}])
    assert "lines ['w3']" in error
    assert "the only valid line ids are ['e1', 'w1']" in error
    assert "no log window" not in error


def test_a_window_id_without_a_window_says_no_window_was_read() -> None:
    error = failed(unknown(), likely_causes=STALLED)
    assert "the only valid line ids are ['e1']" in error
    assert "no log window was read, so there are no w ids" in error


# --- the schema of each call --------------------------------------------------------------------


def test_with_no_passages_the_draft_schema_allows_no_citation() -> None:
    schema = draft_schema(unknown())
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["citations"]["maxItems"] == 0
    assert valid(schema, draft(citations=[]))
    for wrong in (["e1"], ["c1"]):
        assert not valid(schema, draft(citations=wrong))


def test_with_passages_the_draft_schema_allows_only_their_ids() -> None:
    schema = draft_schema(f04())
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["citations"]["items"]["enum"] == ["c1", "c2"]
    assert valid(schema, draft(citations=["c1", "c2"]))
    assert valid(schema, draft(citations=[]))
    for wrong in (["c3"], ["e1"], ["c1", "c9"]):
        assert not valid(schema, draft(citations=wrong))


def test_the_per_call_schemas_leave_the_shared_ones_alone() -> None:
    draft_schema(f04())
    explain_schema(f04())
    chat_schema(f04())
    assert "enum" not in DRAFT_SCHEMA["properties"]["citations"]["items"]
    assert "enum" not in EXPLAIN_SCHEMA["properties"]["citations"]["items"]
    cause = EXPLAIN_SCHEMA["properties"]["likely_causes"]["items"]["properties"]
    assert "enum" not in cause["evidence"]["items"]


def test_the_explain_schema_allows_only_the_lines_it_was_given() -> None:
    context = unknown()
    context.window = ["a"]
    schema = explain_schema(context)
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["citations"]["maxItems"] == 0
    evidence = schema["properties"]["likely_causes"]["items"]["properties"]["evidence"]
    assert evidence["items"]["enum"] == ["e1", "w1"]
    assert valid(schema, explained(likely_causes=STALLED))
    assert not valid(
        schema, explained(likely_causes=[{"cause": "It stalled.", "evidence": ["w2"]}])
    )
    assert not valid(schema, explained(citations=["e1"]))
    # no window read: no w ids at all
    schema = explain_schema(unknown())
    assert not valid(schema, explained(likely_causes=STALLED))
    assert valid(schema, explained(likely_causes=[{"cause": "It stalled.", "evidence": ["e1"]}]))


def test_the_explain_schema_with_no_lines_allows_no_evidence() -> None:
    context = unknown()
    context.evidence = []
    schema = explain_schema(context)
    Draft202012Validator.check_schema(schema)
    evidence = schema["properties"]["likely_causes"]["items"]["properties"]["evidence"]
    assert evidence["maxItems"] == 0


def test_a_chat_turn_solution_is_cut_the_same_way() -> None:
    schema = chat_schema(unknown())
    Draft202012Validator.check_schema(schema)
    turn = {"message": "Here it is.", "ready": True}
    assert valid(schema, {**turn, "solution": draft(citations=[])})
    assert not valid(schema, {**turn, "solution": draft(citations=["e1"])})
    assert valid(schema, {**turn, "solution": None})


# --- through the gateway ------------------------------------------------------------------------


async def explain(context: SolutionContext, provider: StubProvider) -> dict[str, Any]:
    async def gather() -> SolutionContext:
        return context

    graph = build_graph(LLMGateway(CONFIG, provider=provider), gather)
    state: dict[str, Any] = await graph.ainvoke({"deadline": time.monotonic() + 20})
    return state


async def test_the_model_is_asked_for_the_schema_cut_to_the_incident() -> None:
    provider = StubProvider(responders=STUB_RESPONDERS)
    await explain(unknown(), provider)
    [request] = provider.requests
    assert request.schema["properties"]["citations"]["maxItems"] == 0


async def test_a_model_that_cites_a_line_id_is_never_shown_the_citation() -> None:
    def cites_a_line(request: Any) -> dict[str, Any]:
        return {**stub_explain(request), "citations": ["e1"]}

    provider = StubProvider(responders={**STUB_RESPONDERS, EXPLAIN_TASK: cites_a_line})
    state = await explain(unknown(), provider)
    assert state["draft"] is None  # the gateway refused it against the schema, twice


async def test_a_model_that_cites_nothing_with_no_passages_is_accepted() -> None:
    def cites_none(request: Any) -> dict[str, Any]:
        return {**stub_explain(request), "citations": []}

    context = unknown()
    provider = StubProvider(responders={**STUB_RESPONDERS, EXPLAIN_TASK: cites_none})
    state = await explain(context, provider)
    assert state["draft"]["citations"] == []
    assert validate_draft(state["draft"], context, min_citations=2).error is None


def test_the_explain_messages_carry_the_line_ids_with_the_window() -> None:
    context = unknown()
    context.window = ["09:00 stalled"]
    sent = "\n".join(m.content for m in build_explain_messages(context, []))
    assert '"line_ids"' in sent and '"w1"' in sent
