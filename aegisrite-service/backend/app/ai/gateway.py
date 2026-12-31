"""The LLM gateway (story 09, detection plan 10, decision G13): the one way Aegis calls a model.

    llm = await model_gateways().for_agent("detect")   # the model an Admin linked to it
    result = await llm.complete_structured(task, messages, schema, timeout)
    if isinstance(result, Unavailable): ...  # the caller's fallback decides

It never raises for a model problem; it returns `Unavailable(reason)`. Before sending:

- every message passes through the shared redaction library (G3);
- data messages (log lines, anything read from a product) are quoted inside an explicit
  boundary, and lines in them that read like instructions are flagged on the result;
- data is cut, whole lines at a time, to stay under LLM_MAX_INPUT_CHARS. Instructions never are:
  if they alone are over it, the call is `Unavailable("input_too_large")`.

After receiving: the answer is checked against the schema, with one repair attempt. The whole
call, repair included, is limited to the smaller of the caller's budget and
LLM_TIMEOUT_SECONDS. Each call is one OpenTelemetry span with model, tokens, latency and
outcome, and never the prompt or the answer.
"""

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Self

import httpx
from aegis_redaction import Redactor
from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match
from opentelemetry import trace

from app.ai.providers import (
    AnthropicProvider,
    OpenAIProvider,
    Provider,
    ProviderReply,
    ProviderRequest,
    StubProvider,
    provider_error,
)
from app.ai.screening import quote
from app.ai.usage import CallUsage, UsageSink
from app.core.metrics import LLM_CALLS, LLM_LATENCY, LLM_MODEL_DOWN
from app.prompts import render
from app.settings.model import ModelConfig

_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def _json_in(text: str) -> Any:
    """The JSON a reply carries: the whole reply, a fenced block anywhere in it, or the first JSON
    object or array in the words around it ("Certainly! Here is the JSON: ..."). Plain
    open-source endpoints often add words; a repair attempt is for answers that are wrong."""
    for candidate in [text, *(m.group(1) for m in _FENCE.finditer(text))]:
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    decoder = json.JSONDecoder()
    for start, char in enumerate(text):
        if char in "{[":
            try:
                value, _ = decoder.raw_decode(text, start)
            except ValueError:
                continue
            if isinstance(value, dict | list):
                return value
    raise ValueError("no JSON in the reply")


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user"]
    content: str
    # Set for text read from a product (log lines, records): sent as quoted data under this
    # label, never as instructions.
    data_label: str | None = None

    @classmethod
    def system(cls, content: str) -> Self:
        return cls("system", content)

    @classmethod
    def user(cls, content: str) -> Self:
        return cls("user", content)

    @classmethod
    def data(cls, label: str, content: str) -> Self:
        return cls("user", content, data_label=label)


@dataclass(frozen=True)
class Completion:
    value: Any
    model: str
    attempts: int  # 2 when the first answer was repaired
    latency_ms: int
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Lines in the data that read like instructions to a model, for the caller to show.
    flagged: tuple[str, ...] = ()


@dataclass(frozen=True)
class Unavailable:
    # timeout, unreachable, error_status, bad_response, invalid_output, input_too_large,
    # model_down (story 14: after LLM_BREAKER_FAILURES outages in a row, for a while),
    # no_model (story M-05: no usable model is linked to the agent)
    reason: str
    detail: str = ""
    flagged: tuple[str, ...] = ()


@dataclass
class _Prepared:
    messages: list[dict[str, str]]
    flagged: tuple[str, ...]
    sent_chars: int
    cut_lines: int = 0


class StreamUnavailable(Exception):  # noqa: N818  (it carries an Unavailable)
    """A streamed answer that couldn't be had, or stopped; `unavailable` says why."""

    def __init__(self, unavailable: Unavailable) -> None:
        super().__init__(unavailable.reason)
        self.unavailable = unavailable


@dataclass
class _Usage:
    model: str = ""
    input_tokens: int | None = None
    output_tokens: int | None = None
    attempts: int = 0

    def add(self, reply: ProviderReply) -> None:
        self.attempts += 1
        self.model = reply.model
        if reply.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + reply.input_tokens
        if reply.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + reply.output_tokens


# What says the model is down, rather than that it answered badly (story 14).
OUTAGES = frozenset({"timeout", "unreachable", "error_status", "bad_response"})
# Below this many seconds, a call isn't attempted (the caller's fallback answers instead).
MIN_CALL_SECONDS = 1.0


def _is_outage(result: Unavailable, usage: _Usage, budget: float, cap: float) -> bool:
    """A timeout says the model is down only when it never answered and had its full time: a
    slow repair after an answer, or a call the caller left little time, doesn't (S3-08)."""
    if result.reason not in OUTAGES:
        return False
    if result.reason == "timeout":
        return usage.attempts == 0 and budget >= cap
    return True


class ModelBreaker:
    """Takes the model as down after `failures` outages in a row, for `seconds`; then lets one
    call through to try again. A success closes it."""

    def __init__(
        self, failures: int, seconds: float, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.failures, self.seconds, self.clock = failures, seconds, clock
        self.in_a_row = 0
        self.open_until: float | None = None

    @property
    def open(self) -> bool:
        return self.open_until is not None and self.clock() < self.open_until

    def failed(self) -> None:
        self.in_a_row += 1
        if self.in_a_row >= self.failures:
            self.open_until = self.clock() + self.seconds

    def succeeded(self) -> None:
        self.in_a_row, self.open_until = 0, None


class LLMGateway:
    def __init__(
        self,
        config: ModelConfig,
        *,
        provider: Provider | None = None,
        redactor: Redactor | None = None,
        tracer: trace.Tracer | None = None,
        clock: Callable[[], float] = time.monotonic,
        agent_key: str | None = None,
        usage_sink: UsageSink | None = None,
        provider_label: str = "",
    ) -> None:
        self.config = config
        # Set for a gateway built for an agent's linked model: each call it makes is recorded.
        self.agent_key = agent_key
        self.usage_sink = usage_sink
        self.provider_label = provider_label
        self.provider = provider or build_provider(config)
        self.redactor = redactor or Redactor()
        self.tracer = tracer or trace.get_tracer("aegis.llm")
        self.breaker = ModelBreaker(config.breaker_failures, config.breaker_seconds, clock)

    async def complete_structured(
        self,
        task: str,
        messages: Sequence[Message],
        schema: dict[str, Any],
        timeout: float,
        *,
        answer: bool = False,
        max_output_tokens: int | None = None,
    ) -> Completion | Unavailable:
        """Ask the model for a value matching `schema`, within `timeout` seconds, and at most
        LLM_TIMEOUT_SECONDS, or LLM_ANSWER_TIMEOUT_SECONDS for a call that writes a whole
        `answer` (a draft, an explanation, a chat reply).

        `task` names the call in metrics and traces (a fixed name such as
        "detection.classify", never data). An invalid schema is the caller's bug and raises.
        `max_output_tokens` caps what the model may write (None: the server's own limit).
        """
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        cap = self.config.answer_timeout_seconds if answer else self.config.timeout_seconds
        budget = max(min(timeout, cap), 0.0)
        started = time.monotonic()
        usage = _Usage()
        with self.tracer.start_as_current_span("llm.complete_structured") as span:
            span.set_attribute("gen_ai.system", self.provider.name)
            span.set_attribute("gen_ai.request.model", self.config.model or self.provider.name)
            span.set_attribute("aegis.llm.task", task)
            span.set_attribute("aegis.llm.budget_seconds", budget)
            # The global prompt first, the rules every agent follows; then the agent's own.
            prepared = self._prepare([Message.system(render("global")), *messages])
            if isinstance(prepared, Unavailable):
                result: Completion | Unavailable = prepared
            else:
                span.set_attribute("aegis.llm.input_chars", prepared.sent_chars)
                span.set_attribute("aegis.llm.cut_lines", prepared.cut_lines)
                span.set_attribute("aegis.llm.flagged_lines", len(prepared.flagged))
                if self.config.provider == "none":
                    # No model linked, or one that can't be used here: the fallback decides.
                    result = Unavailable("no_model", self.config.unavailable, prepared.flagged)
                elif self.breaker.open:
                    # Known to be down: answer now, so the caller's fallback decides at once.
                    result = Unavailable(
                        "model_down",
                        f"{self.breaker.in_a_row} outages in a row; trying again later",
                        prepared.flagged,
                    )
                elif budget < MIN_CALL_SECONDS:
                    # Too little time left for any model to answer: not tried, and not an outage.
                    result = Unavailable(
                        "no_time", f"only {budget:.1f} s were left for the call", prepared.flagged
                    )
                else:
                    result = await self._call(
                        task, prepared, schema, validator, budget, usage, max_output_tokens
                    )
                    if isinstance(result, Unavailable) and _is_outage(result, usage, budget, cap):
                        self.breaker.failed()
                    elif usage.attempts:
                        self.breaker.succeeded()
                LLM_MODEL_DOWN.labels(self.provider.name).set(1 if self.breaker.open else 0)
            latency = time.monotonic() - started
            outcome = (
                result.reason
                if isinstance(result, Unavailable)
                else ("repaired" if usage.attempts > 1 else "ok")
            )
            span.set_attribute("aegis.llm.outcome", outcome)
            span.set_attribute("aegis.llm.attempts", usage.attempts)
            span.set_attribute("aegis.llm.latency_ms", int(latency * 1000))
            if usage.model:
                span.set_attribute("gen_ai.response.model", usage.model)
            if usage.input_tokens is not None:
                span.set_attribute("gen_ai.usage.input_tokens", usage.input_tokens)
            if usage.output_tokens is not None:
                span.set_attribute("gen_ai.usage.output_tokens", usage.output_tokens)
            if isinstance(result, Unavailable):
                span.set_status(trace.StatusCode.ERROR, result.reason)
        LLM_CALLS.labels(task, self.provider.name, outcome).inc()
        LLM_LATENCY.labels(task, self.provider.name).observe(latency)
        if self.usage_sink is not None and self.agent_key and usage.attempts:
            await self.usage_sink(
                CallUsage(
                    agent_key=self.agent_key,
                    provider=self.provider_label or self.provider.name,
                    model=usage.model or self.config.model,
                    task=task,
                    outcome=outcome,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    latency_ms=int(latency * 1000),
                )
            )
        if isinstance(result, Completion):
            return Completion(
                value=result.value,
                model=usage.model,
                attempts=usage.attempts,
                latency_ms=int(latency * 1000),
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                flagged=result.flagged,
            )
        return result

    async def stream_text(
        self, task: str, messages: Sequence[Message], timeout: float
    ) -> AsyncIterator[str]:
        """The model's answer as plain text, piece by piece as it writes it, for a person to
        watch (Ask Aegis). Its input is prepared as for any call; its output is masked like the
        input, each piece held back to the end of a word, so a secret is masked whole.

        Raises StreamUnavailable, before the first piece when there is no model, it is down or
        its provider can't stream (the caller asks for the answer whole instead), or later when
        the stream breaks."""
        stream = getattr(self.provider, "stream", None)
        budget = max(min(timeout, self.config.answer_timeout_seconds), 0.0)
        prepared = self._prepare([Message.system(render("global")), *messages])
        if isinstance(prepared, Unavailable):
            raise StreamUnavailable(prepared)
        if self.config.provider == "none":
            raise StreamUnavailable(Unavailable("no_model", self.config.unavailable))
        if self.breaker.open:
            raise StreamUnavailable(Unavailable("model_down", "the model is taken as down"))
        if stream is None:
            raise StreamUnavailable(Unavailable("no_stream", "its provider can't stream"))
        if budget < MIN_CALL_SECONDS:
            raise StreamUnavailable(Unavailable("no_time", f"only {budget:.1f} s were left"))
        started = time.monotonic()
        outcome = "ok"
        pending = ""
        request = ProviderRequest(task, list(prepared.messages), {}, timeout_seconds=budget)
        try:
            async with asyncio.timeout(budget):
                async for piece in stream(request):
                    pending += piece
                    cut = max(pending.rfind(" "), pending.rfind("\n"))
                    if cut >= 0:
                        ready, pending = pending[: cut + 1], pending[cut + 1 :]
                        yield self.redactor.redact_text(ready)
            if pending:
                yield self.redactor.redact_text(pending)
            self.breaker.succeeded()
        except (TimeoutError, httpx.TimeoutException) as exc:
            outcome = "timeout"
            self.breaker.failed()
            raise StreamUnavailable(
                Unavailable("timeout", f"no answer within {budget:g} s")
            ) from exc
        except httpx.HTTPStatusError as exc:
            outcome = "error_status"
            self.breaker.failed()
            said = provider_error(exc.response, self.config.api_key)
            detail = f"the endpoint answered HTTP {exc.response.status_code}"
            raise StreamUnavailable(
                Unavailable("error_status", f"{detail}: {said}" if said else detail)
            ) from exc
        except httpx.HTTPError as exc:
            outcome = "unreachable"
            self.breaker.failed()
            raise StreamUnavailable(
                Unavailable("unreachable", f"{type(exc).__name__}: {exc}"[:500])
            ) from exc
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            outcome = "bad_response"
            raise StreamUnavailable(
                Unavailable("bad_response", f"{type(exc).__name__}: {exc}"[:500])
            ) from exc
        finally:
            LLM_CALLS.labels(task, self.provider.name, outcome).inc()
            LLM_LATENCY.labels(task, self.provider.name).observe(time.monotonic() - started)
            LLM_MODEL_DOWN.labels(self.provider.name).set(1 if self.breaker.open else 0)

    def _prepare(self, messages: Sequence[Message]) -> _Prepared | Unavailable:
        """Redact everything, quote data, and keep the total under the size cap."""
        cap = self.config.max_input_chars
        instructions = [
            self.redactor.redact_text(m.content) for m in messages if m.data_label is None
        ]
        room = cap - sum(len(text) for text in instructions)
        if room < 0:
            return Unavailable("input_too_large", f"instructions alone are over {cap} characters")
        prepared: list[dict[str, str]] = []
        flagged: list[str] = []
        cut = 0
        given = iter(instructions)
        for message in messages:
            if message.data_label is None:
                prepared.append({"role": message.role, "content": next(given)})
                continue
            # Only what could fit is redacted: a huge input can't hold the call up.
            head, left_out = _within(message.content, room)
            # the label is redacted too: it can be taken from what was read (a file path)
            quoted = quote(
                self.redactor.redact_text(message.data_label),
                self.redactor.redact_text(head),
                room,
                already_cut=left_out,
            )
            room -= len(quoted.text)
            flagged.extend(quoted.flagged)
            cut += quoted.cut_lines
            prepared.append({"role": message.role, "content": quoted.text})
        return _Prepared(
            messages=prepared,
            flagged=tuple(flagged),
            sent_chars=sum(len(m["content"]) for m in prepared),
            cut_lines=cut,
        )

    async def _call(
        self,
        task: str,
        prepared: _Prepared,
        schema: dict[str, Any],
        validator: Draft202012Validator,
        budget: float,
        usage: _Usage,
        max_output_tokens: int | None = None,
    ) -> Completion | Unavailable:
        deadline = time.monotonic() + budget
        flagged = prepared.flagged

        async def ask(messages: list[dict[str, str]]) -> ProviderReply:
            remaining = max(deadline - time.monotonic(), 0.001)
            reply = await self.provider.complete(
                ProviderRequest(
                    task,
                    messages,
                    schema,
                    timeout_seconds=remaining,
                    max_output_tokens=max_output_tokens,
                )
            )
            usage.add(reply)
            return reply

        try:
            async with asyncio.timeout(budget):
                messages = list(prepared.messages)
                if self.config.structured_output != "json_schema":
                    # The server isn't given the schema (an open-source server without JSON
                    # schema support, story M-05): the instructions say it instead, as the last
                    # user turn, since some chat templates refuse a system message out of place.
                    messages.append(
                        {
                            "role": "user",
                            "content": render(
                                "gateway/json_only", schema=json.dumps(schema, sort_keys=True)
                            ),
                        }
                    )
                reply = await ask(messages)
                value, error = self._parse(reply.text, validator)
                if error is not None:
                    messages += [
                        {"role": "assistant", "content": self.redactor.redact_text(reply.text)},
                        {
                            "role": "user",
                            "content": render(
                                "gateway/repair", error=self.redactor.redact_text(error)
                            ),
                        },
                    ]
                    reply = await ask(messages)
                    value, error = self._parse(reply.text, validator)
                if error is not None:
                    return Unavailable("invalid_output", error[:500], flagged)
        except (TimeoutError, httpx.TimeoutException):
            return Unavailable("timeout", f"no answer within {budget:g} s", flagged)
        except httpx.HTTPStatusError as exc:
            said = provider_error(exc.response, self.config.api_key)
            detail = f"the endpoint answered HTTP {exc.response.status_code}"
            return Unavailable("error_status", f"{detail}: {said}" if said else detail, flagged)
        except httpx.HTTPError as exc:
            return Unavailable("unreachable", f"{type(exc).__name__}: {exc}"[:500], flagged)
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            return Unavailable("bad_response", f"{type(exc).__name__}: {exc}"[:500], flagged)
        return Completion(value=value, model=usage.model, attempts=0, latency_ms=0, flagged=flagged)

    @staticmethod
    def _parse(text: str, validator: Draft202012Validator) -> tuple[Any, str | None]:
        try:
            value = _json_in(text)
        except ValueError as exc:
            return None, f"not JSON ({exc})"
        error = best_match(validator.iter_errors(value))
        if error is not None:
            where = "/".join(str(p) for p in error.absolute_path) or "the top level"
            return None, f"at {where}: {error.message}"
        return value, None


def _within(text: str, limit: int) -> tuple[str, int]:
    """The whole lines at the start of `text` that fit in `limit` characters (or the first
    `limit` characters of a single longer line), and how many lines were left out."""
    if len(text) <= limit:
        return text, 0
    end = text.rfind("\n", 0, max(limit, 0) + 1)
    head = text[:end] if end > 0 else text[: max(limit, 0)]
    return head, len(text.splitlines()) - len(head.splitlines())


def build_provider(config: ModelConfig) -> Provider:
    if config.provider in ("openai", "azure"):
        return OpenAIProvider(config)
    if config.provider == "anthropic":
        return AnthropicProvider(config)
    return StubProvider()
