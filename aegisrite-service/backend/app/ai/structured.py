"""The plain-code agents' one structured model call: ask, check the answer in code, and when the
check fails ask once more with the reason (docs/agents/how-we-build-agents.md).

Detect, the planning fit and plan, the Verify fix record and the Oversight review each did this by
hand. The gateway already repairs a reply that does not match the schema (one repair, reported as
`Completion.attempts == 2`); this is the second layer, for what a schema cannot say (an entity
that must exist, a plan that must use catalog actions). One retry at most, and none when the
gateway already spent its repair on this answer.
"""

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from app.ai.gateway import Completion, LLMGateway, Message, Unavailable
from app.prompts import render

# Below this many seconds left, no call is attempted.
MIN_CALL_SECONDS = 0.5
MAX_ATTEMPTS = 2

OK = "ok"
UNAVAILABLE = "unavailable"  # the gateway could not answer: `reason` is its reason
INVALID = "invalid"  # answered, but never an answer that passed `validate`: `error` says why
NO_TIME = "no_time"  # the budget ran out before a call could be made
NO_MODEL = "no_model"  # no model linked (only with `precheck`)
MODEL_DOWN = "model_down"  # the breaker is open (only with `precheck`)


@dataclass(frozen=True)
class Attempt:
    """One model call, for the agent's run steps."""

    number: int
    latency_ms: int
    output: Any  # the answer, or the gateway's reason
    error: str | None  # why the answer was refused; None when accepted or unavailable


@dataclass(frozen=True)
class Structured:
    kind: str
    completion: Completion | None = None
    reason: str = ""  # the gateway's reason when UNAVAILABLE
    detail: str = ""  # and its detail
    error: str | None = None  # the last validation error when INVALID
    latency_ms: int = 0
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.kind == OK

    @property
    def value(self) -> Any:
        if self.completion is None:
            raise RuntimeError("no value: the model gave no valid answer")
        return self.completion.value

    @property
    def skipped(self) -> str:
        """One word for why there is no answer, for the callers that report one."""
        if self.kind == UNAVAILABLE:
            return self.reason
        return {NO_TIME: "timeout"}.get(self.kind, self.kind)


async def structured_call(
    llm: LLMGateway,
    task: str,
    messages: Sequence[Message],
    schema: dict[str, Any],
    *,
    budget_seconds: float,
    validate: Callable[[Any], str | None] | None = None,
    retry_prompt: str | None = None,
    answer: bool = False,
    precheck: bool = False,
) -> Structured:
    """Ask for a value matching `schema`; `validate` returns why an answer can't be used (a
    sentence the model can fix) or None. A failed check retries once with `retry_prompt`
    (rendered with `error`). Never raises for the model; `precheck` skips the call, saying why,
    when no model is linked or the breaker is open."""
    if precheck:
        if llm.config.provider == "none":
            return Structured(NO_MODEL)
        if llm.breaker.open:
            return Structured(MODEL_DOWN)
    started = time.monotonic()
    deadline = started + budget_seconds
    conversation: Sequence[Message] = messages
    attempts: list[Attempt] = []
    error: str | None = None
    for number in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= MIN_CALL_SECONDS:
            return Structured(NO_TIME, attempts=attempts, latency_ms=_ms(started))
        called = time.monotonic()
        result = await llm.complete_structured(
            task, conversation, schema, timeout=remaining, answer=answer
        )
        if isinstance(result, Unavailable):
            attempts.append(Attempt(number, _ms(called), result.reason, None))
            return Structured(
                UNAVAILABLE,
                reason=result.reason,
                detail=result.detail,
                attempts=attempts,
                latency_ms=_ms(started),
            )
        error = validate(result.value) if validate else None
        attempts.append(Attempt(number, _ms(called), result.value, error))
        if error is None:
            return Structured(OK, result, attempts=attempts, latency_ms=_ms(started))
        if number == MAX_ATTEMPTS or result.attempts > 1 or retry_prompt is None:
            break
        conversation = [*messages, Message.user(render(retry_prompt, error=error))]
    return Structured(INVALID, error=error, attempts=attempts, latency_ms=_ms(started))


def _ms(since: float) -> int:
    return int((time.monotonic() - since) * 1000)
