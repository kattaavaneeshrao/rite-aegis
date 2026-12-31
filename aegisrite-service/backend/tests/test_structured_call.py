"""The shared structured-call helper (app.ai.structured), on a fake model. No database."""

from dataclasses import replace
from typing import Any

from app.ai import LLMGateway, Message
from app.ai.models import stand_in
from app.ai.providers import StubProvider
from app.ai.structured import INVALID, NO_MODEL, NO_TIME, OK, UNAVAILABLE, structured_call

SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["word"],
    "properties": {"word": {"type": "string"}},
}


def check(value: Any) -> str | None:
    return None if value["word"] == "good" else "`word` is not good"


def gateway(replies: list[Any]) -> tuple[LLMGateway, StubProvider]:
    provider = StubProvider(replies=replies)
    return LLMGateway(stand_in().config, provider=provider), provider


async def ask(llm: LLMGateway, *, budget_seconds: float = 10, precheck: bool = False) -> Any:
    return await structured_call(
        llm,
        "test.task",
        [Message.system("Say a word.")],
        SCHEMA,
        budget_seconds=budget_seconds,
        validate=check,
        retry_prompt="verify/draft_retry",
        precheck=precheck,
    )


async def test_a_good_answer_is_accepted_at_once() -> None:
    llm, provider = gateway([{"word": "good"}])
    outcome = await ask(llm)
    assert outcome.kind == OK and outcome.value == {"word": "good"}
    assert len(outcome.attempts) == 1 and len(provider.requests) == 1


async def test_a_refused_answer_is_asked_again_with_the_reason() -> None:
    llm, provider = gateway([{"word": "bad"}, {"word": "good"}])
    outcome = await ask(llm)
    assert outcome.ok and [a.error for a in outcome.attempts] == ["`word` is not good", None]
    assert "`word` is not good" in provider.requests[1].messages[-1]["content"]


async def test_two_refused_answers_are_invalid() -> None:
    llm, provider = gateway([{"word": "bad"}, {"word": "worse"}])
    outcome = await ask(llm)
    assert outcome.kind == INVALID and outcome.error == "`word` is not good"
    assert outcome.skipped == "invalid" and len(provider.requests) == 2


async def test_a_model_that_cannot_answer_is_unavailable_with_its_reason() -> None:
    llm, _ = gateway(["not json at all", "still not json"])
    outcome = await ask(llm)
    assert outcome.kind == UNAVAILABLE and outcome.skipped == outcome.reason != ""


async def test_no_time_left_makes_no_call() -> None:
    llm, provider = gateway([{"word": "good"}])
    outcome = await ask(llm, budget_seconds=0.1)
    assert outcome.kind == NO_TIME and outcome.skipped == "timeout"
    assert not provider.requests


async def test_precheck_skips_when_no_model_is_linked() -> None:
    llm = LLMGateway(replace(stand_in().config, provider="none"), provider=StubProvider())
    outcome = await ask(llm, precheck=True)
    assert outcome.kind == NO_MODEL and outcome.skipped == "no_model"
