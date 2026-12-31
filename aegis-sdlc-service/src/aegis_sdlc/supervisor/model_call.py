"""One structured decision from a model through the Aegis gateway, shared by the Supervisor and the Dev Lead.

A reply that does not match the schema, or a decision that cannot be carried out, is sent back with the reason; a
gateway error is retried. After `ATTEMPTS` tries the caller gets `DecisionUnavailable` and pauses the work item:
no programmed route ever stands in for the model.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ValidationError

from aegis_sdlc.ai.gateway import LLMClient, LLMMessage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.errors import LLMError

logger = logging.getLogger(__name__)

# one try and two retries (FR-FAIL-01)
ATTEMPTS = 3
PROMPTS = Path(__file__).resolve().parent.parent / "prompts"


class DecisionUnavailable(Exception):
    """No decision after every attempt (the gateway failed, or every reply was refused). The work item waits."""


@dataclass(frozen=True)
class Instructions:
    """A decider's contract and the business rules, with the hash the audit log records for the rules."""

    contract: str
    contract_label: str
    rules: str
    rules_sha256: str

    @classmethod
    def load(cls, folder: str, version: str) -> Instructions:
        """Read `prompts/<folder>/<folder>.<version>.md` and `prompts/<folder>/rules.md`."""
        contract = (PROMPTS / folder / f"{folder}.{version}.md").read_text(encoding="utf-8")
        rules = (PROMPTS / folder / "rules.md").read_text(encoding="utf-8")
        return cls(
            contract=contract,
            contract_label=f"{folder}.{version}",
            rules=rules,
            rules_sha256=hashlib.sha256(rules.encode()).hexdigest(),
        )


@dataclass(frozen=True)
class ModelReply[D: BaseModel]:
    """A decision that can be carried out, and how it was obtained."""

    decision: D
    model: str
    attempts: int
    input_tokens: int
    output_tokens: int
    refused: tuple[str, ...]


async def ask_model[D: BaseModel](
    llm: LLMClient,
    *,
    agent_key: str,
    messages: Sequence[LLMMessage],
    decision_type: type[D],
    schema: dict[str, JsonValue],
    check: Callable[[D], list[str]],
    incident_id: str | None,
    timeout_s: float,
) -> ModelReply[D]:
    """Ask the model for one decision of `decision_type` that `check` finds nothing wrong with.

    Raises:
        DecisionUnavailable: Every attempt failed or was refused.
    """
    history = list(messages)
    refused: list[str] = []
    tokens_in = tokens_out = 0
    last = "no attempt was made"
    for attempt in range(1, ATTEMPTS + 1):
        try:
            completion = await llm.complete(
                agent_key, history, schema, incident_id=incident_id, timeout_s=timeout_s
            )
        except LLMError as exc:
            last = f"the model gateway failed ({exc.code})"
            logger.warning(
                "decider's model call failed",
                extra={"context": {"agent_key": agent_key, "attempt": attempt, "code": exc.code}},
            )
            continue
        tokens_in += completion.input_tokens or 0
        tokens_out += completion.output_tokens or 0
        try:
            decision = decision_type.model_validate(completion.value)
        except ValidationError as exc:
            why = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or 'reply'}: {e['msg']}" for e in exc.errors()
            )
            last = f"the reply did not match the schema ({why})"
        else:
            found = check(decision)
            if not found:
                return ModelReply(
                    decision=decision,
                    model=completion.model,
                    attempts=attempt,
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    refused=tuple(refused),
                )
            last = "the decision cannot be carried out: " + "; ".join(found)
        refused.append(last)
        logger.warning(
            "decider's reply refused",
            extra={"context": {"agent_key": agent_key, "attempt": attempt, "why": last[:300]}},
        )
        history = [*history, LLMMessage("user", f"Your previous reply was refused: {last}. Reply again.")]
    logger.error(
        "no decision from the decider's model",
        extra={"context": {"agent_key": agent_key, "attempts": ATTEMPTS, "why": last[:300]}},
    )
    raise DecisionUnavailable(last)


# the steps a too-long history's strings are shortened to before older entries are left out
_HISTORY_STRING_CAPS = (2000, 600, 200)


def _clip(value: JsonValue, cap: int) -> JsonValue:
    """`value` with every string longer than `cap` shortened (and marked)."""
    if isinstance(value, str):
        return value if len(value) <= cap else f"{value[:cap]}... [{len(value) - cap} more characters]"
    if isinstance(value, list):
        return [_clip(v, cap) for v in value]
    if isinstance(value, dict):
        return {k: _clip(v, cap) for k, v in value.items()}
    return value


def fit_state(state: dict[str, JsonValue], *, history_key: str, max_chars: int) -> str:
    """A decider's state as JSON of at most `max_chars` characters, never cut as text (it stays valid JSON).

    Everything but the history is kept whole and comes first (the question, a person's answer, the decider's earlier
    decisions, what is refused, the limits). When the whole does not fit, the history's long strings are shortened
    step by step, then its oldest entries are left out, with how many were.
    """
    history = state.get(history_key)
    entries = list(history) if isinstance(history, list) else []
    rest = {k: v for k, v in state.items() if k != history_key}

    def render(kept: list[JsonValue], left_out: int, head: dict[str, JsonValue]) -> str:
        doc: dict[str, JsonValue] = {**head}
        if left_out:
            doc[f"{history_key}_older_entries_left_out"] = left_out
        doc[history_key] = kept
        return json.dumps(doc, ensure_ascii=False, indent=1)

    text = render(entries, 0, rest)
    if len(text) <= max_chars:
        return text
    for cap in _HISTORY_STRING_CAPS:
        text = render([_clip(e, cap) for e in entries], 0, rest)
        if len(text) <= max_chars:
            return text
    short = [_clip(e, _HISTORY_STRING_CAPS[-1]) for e in entries]
    for left_out in range(1, len(short) + 1):
        text = render(short[left_out:], left_out, rest)
        if len(text) <= max_chars:
            return text
    # even without any history it is too long: the rest's strings are shortened as well
    head = _clip(rest, _HISTORY_STRING_CAPS[-1])
    return render([], len(entries), head if isinstance(head, dict) else rest)
