"""The solution step's model calls, all through the LLM gateway (G21):

- `solution.draft`: a known fault's solution, on the straight path (story 22);
- `solution.investigate`: one step of the investigation loop, the next tool or done (story 23);
- `solution.explain`: an unknown anomaly's explanation after the loop: a timeline, likely causes
  tied to their lines, the checks to run next, and an action only if one clearly fits.

Prompts are in app/prompts/diagnose/. The incident's facts go as instructions; its evidence
lines, the knowledge passages and past incidents go as quoted data, never as instructions.
"""

import copy
import json
from collections.abc import Callable, Iterable
from typing import Any

from app.ai.gateway import Message
from app.ai.providers import ProviderRequest
from app.ai.screening import BEGIN, END
from app.prompts import render
from app.solution.context import SolutionContext, natural
from app.solution.tools import DONE, TOOLS

TASK = "solution.draft"
INVESTIGATE_TASK = "solution.investigate"
EXPLAIN_TASK = "solution.explain"
# Story 27a (G36): one turn of talking the solution through with a person.
CHAT_TASK = "solution.chat"
INCIDENT_HEADER = "Incident:\n"
SO_FAR_HEADER = "Investigation so far:\n"

DRAFT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["cause", "steps", "risks", "recommended_actions", "confidence", "citations"],
    "properties": {
        "cause": {"type": "string", "minLength": 10, "maxLength": 1500},
        "steps": {
            "type": "array",
            "minItems": 1,
            "maxItems": 12,
            "items": {"type": "string", "minLength": 3, "maxLength": 400},
        },
        "risks": {
            "type": "array",
            "maxItems": 8,
            "items": {"type": "string", "minLength": 3, "maxLength": 400},
        },
        "recommended_actions": {
            "type": "array",
            "maxItems": 6,
            "items": {"type": "string", "pattern": "^A[0-9]{2,3}$"},
        },
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "citations": {
            "type": "array",
            "maxItems": 10,
            "items": {"type": "string", "maxLength": 16},
        },
    },
}


STEP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["tool", "arguments", "reason"],
    "properties": {
        "tool": {"enum": [*TOOLS, DONE]},
        "arguments": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "minutes": {"type": "integer", "minimum": 1, "maximum": 60},
                "hours": {"type": "integer", "minimum": 1, "maximum": 48},
                "text": {"type": "string", "maxLength": 500},
                "query": {"type": "string", "maxLength": 300},
                "box": {"type": "string", "maxLength": 100},
            },
        },
        "reason": {"type": "string", "minLength": 5, "maxLength": 300},
    },
}

EXPLAIN_SCHEMA: dict[str, Any] = {
    **DRAFT_SCHEMA,
    "required": [*DRAFT_SCHEMA["required"], "likely_causes", "timeline"],
    "properties": {
        **DRAFT_SCHEMA["properties"],
        "likely_causes": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["cause", "evidence"],
                "properties": {
                    "cause": {"type": "string", "minLength": 5, "maxLength": 400},
                    "evidence": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {"type": "string", "pattern": "^[ew][0-9]{1,3}$"},
                    },
                },
            },
        },
        "timeline": {
            "type": "array",
            "maxItems": 15,
            "items": {"type": "string", "minLength": 3, "maxLength": 300},
        },
    },
}


def _only(items: dict[str, Any], ids: Iterable[str]) -> dict[str, Any]:
    """An array of ids that may hold only `ids`: nothing at all when there are none."""
    allowed = natural(ids)
    if not allowed:
        return {**items, "maxItems": 0, "items": {"type": "string", "maxLength": 16}}
    return {**items, "items": {"type": "string", "enum": allowed}}


def draft_schema(context: SolutionContext) -> dict[str, Any]:
    """The draft's schema for this incident: `citations` can only hold the passages it was
    given, and must be empty when there are none. The gateway checks every answer against it
    and asks the server for it, so a model can't cite a line id or a guessed one."""
    schema = copy.deepcopy(DRAFT_SCHEMA)
    schema["properties"]["citations"] = _only(
        schema["properties"]["citations"], context.citation_ids
    )
    return schema


def explain_schema(context: SolutionContext) -> dict[str, Any]:
    """The explanation's schema for this incident: as the draft's, and each likely cause points
    only at lines it was given (e1.. evidence; w1.. only when a log window was read)."""
    schema = copy.deepcopy(EXPLAIN_SCHEMA)
    schema["properties"]["citations"] = _only(
        schema["properties"]["citations"], context.citation_ids
    )
    cause = schema["properties"]["likely_causes"]["items"]["properties"]
    cause["evidence"] = _only(cause["evidence"], context.line_ids)
    if context.line_ids:
        # A likely cause no line supports is a guess: each points at least one line.
        cause["evidence"]["minItems"] = 1
    return schema


def chat_schema(context: SolutionContext) -> dict[str, Any]:
    """A chat turn's schema: its solution, when there is one, is cut to this incident."""
    schema = copy.deepcopy(CHAT_SCHEMA)
    schema["properties"]["solution"] = {"anyOf": [{"type": "null"}, draft_schema(context)]}
    return schema


def _evidence(context: SolutionContext) -> str:
    return "\n".join(f"[e{n}] {line}" for n, line in enumerate(context.evidence, start=1))


def _passages(context: SolutionContext) -> str:
    return "\n".join(
        f"[{p.citation_id}] ({p.kind} {p.ref}) {p.heading or p.title or ''}: {p.content}"
        for p in context.knowledge.passages
    )


def _conversation(chat: list[dict[str, str]]) -> str:
    return "\n".join(f"{m['role']}: {m['text']}" for m in chat)


SUMMARY_LABEL = "the incident's summary from the product"
FAILED_ATTEMPT_LABEL = "what Verify found when the fix did not work"
PREVIOUS_FIX_LINE = (
    "A fix already ran on this incident and the product reported success, but Verify then found "
    "the fault was still there (what it found is quoted below). Work out why it did not work, "
    "and do not recommend the same fix again unless the evidence shows it was never applied."
)


def previous_line(context: SolutionContext) -> str:
    """The short line the context prompt carries after Verify sent the incident back."""
    return PREVIOUS_FIX_LINE if context.failed_attempt else ""


def _failed_attempt(context: SolutionContext) -> list[Message]:
    """What Verify found, as quoted data (its check details come from the product)."""
    attempt = context.failed_attempt
    if not attempt:
        return []
    lines = [
        f"attempt {attempt.get('attempt', 1)}: action {attempt.get('action_code') or 'unknown'} "
        f"ran; after a quiet window of {attempt.get('window_seconds', '?')} seconds these checks "
        "failed:"
    ]
    lines += [f"- {c.get('name')}: {c.get('detail')}" for c in attempt.get("failed_checks", [])]
    return [Message.data(FAILED_ATTEMPT_LABEL, "\n".join(lines))]


def _summary(context: SolutionContext) -> Message:
    """The summary carries log text, so it is quoted data, never instructions (S3-05)."""
    return Message.data(SUMMARY_LABEL, context.summary or "(none)")


def build_step_messages(
    context: SolutionContext,
    calls: list[dict[str, Any]],
    steps_left: int,
    chat: list[dict[str, str]] | None = None,
) -> list[Message]:
    """One step of the loop: the incident, what was asked so far, and each tool's answer as
    quoted data."""
    tools = "\n".join(f"- {name}: {what}" for name, what in TOOLS.items())
    asked = [{"tool": c["tool"], "arguments": c["arguments"]} for c in calls]
    messages = [
        Message.system(
            render(
                "diagnose/investigate", product=context.product, tools=tools, steps_left=steps_left
            )
        ),
        Message.user(INCIDENT_HEADER + json.dumps(context.facts(), indent=1, default=str)),
        _summary(context),
        *_failed_attempt(context),
        Message.data("the incident's evidence lines", _evidence(context) or "(none)"),
        *([Message.data("the conversation with the person", _conversation(chat))] if chat else []),
        Message.user(SO_FAR_HEADER + json.dumps(asked, indent=1)),
    ]
    messages += [
        Message.data(f"answer of {c['tool']} {json.dumps(c['arguments'])}", c["result"])
        for c in calls
    ]
    return messages


def build_explain_messages(
    context: SolutionContext, calls: list[dict[str, Any]], feedback: str | None = None
) -> list[Message]:
    window = "\n".join(f"[w{n}] {line}" for n, line in enumerate(context.window, start=1))
    notes = [n for n in (context.knowledge.note, context.past.note) if n]
    if context.known_fault:
        notes.append(f"the incident matched {context.rule}, but nothing relevant was found for it")
    messages = [
        Message.system(render("diagnose/explain", product=context.product)),
        Message.user(INCIDENT_HEADER + json.dumps(context.facts(), indent=1, default=str)),
        _summary(context),
        *_failed_attempt(context),
        Message.user(
            render(
                "diagnose/context",
                plan=" then ".join(f"{s['code']} ({s['preview']})" for s in context.plan) or "none",
                allowed=", ".join(context.allowed) or "none: recommend no action",
                notes=f"Note: {'; '.join(notes)}." if notes else "",
                previous=previous_line(context),
            )
        ),
        Message.data("the incident's evidence lines", _evidence(context) or "(none)"),
        Message.data("the log window", window or "(not read)"),
        Message.data("knowledge-base passages", _passages(context) or "(none found)"),
    ]
    messages += [
        Message.data(f"answer of {c['tool']} {json.dumps(c['arguments'])}", c["result"])
        for c in calls
        if c["tool"] not in ("log_window", "search_knowledge")  # already above, with their ids
    ]
    if feedback:
        messages.append(Message.user(render("diagnose/retry", error=feedback)))
    return messages


CHAT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["message", "ready", "solution"],
    "properties": {
        "message": {"type": "string", "minLength": 1, "maxLength": 1500},
        "ready": {"type": "boolean"},
        "solution": {"anyOf": [{"type": "null"}, DRAFT_SCHEMA]},
    },
}


def build_chat_messages(
    context: SolutionContext,
    chat: list[dict[str, str]],
    calls: list[dict[str, Any]],
    current: dict[str, Any] | None,
    feedback: str | None = None,
) -> list[Message]:
    """One chat turn (G36): the incident, the solution shown, the conversation, and what the
    turn's tools found, all as quoted data."""
    window = "\n".join(f"[w{n}] {line}" for n, line in enumerate(context.window, start=1))
    messages = [
        Message.system(render("diagnose/chat", product=context.product)),
        Message.user(INCIDENT_HEADER + json.dumps(context.facts(), indent=1, default=str)),
        _summary(context),
        *_failed_attempt(context),
        Message.user(
            render(
                "diagnose/context",
                plan=" then ".join(f"{s['code']} ({s['preview']})" for s in context.plan) or "none",
                allowed=", ".join(context.allowed) or "none: recommend no action",
                notes="",
                previous=previous_line(context),
            )
        ),
        Message.data("the solution shown now", json.dumps(current or {}, indent=1, default=str)),
        Message.data("the incident's evidence lines", _evidence(context) or "(none)"),
        Message.data("the log window", window or "(not read)"),
        Message.data("knowledge-base passages", _passages(context) or "(none found)"),
        *[
            Message.data(f"answer of {c['tool']} {json.dumps(c['arguments'])}", c["result"])
            for c in calls
            if c["tool"] not in ("log_window", "search_knowledge")
        ],
        Message.data("the conversation with the person", _conversation(chat)),
    ]
    if feedback:
        messages.append(Message.user(render("diagnose/retry", error=feedback)))
    return messages


def build_messages(context: SolutionContext, feedback: str | None = None) -> list[Message]:
    plan = (
        " then ".join(f"{step['code']} ({step['preview']})" for step in context.plan)
        if context.plan
        else "none"
    )
    notes = [n for n in (context.knowledge.note, context.past.note) if n]
    if context.plan_problem:
        notes.append(f"the fault's plan can't be filled: {context.plan_problem}")
    if not context.known_fault:
        notes.append("no known fault describes this incident")
    passages = _passages(context)
    incidents = "\n".join(
        f"- {i.ref} {i.title or ''}: {i.summary} (outcome {i.outcome or '-'}, "
        f"root cause {i.root_cause or '-'})"
        for i in context.past.incidents
    )
    messages = [
        Message.system(render("diagnose/system", product=context.product)),
        # The evidence lines here carry no ids, so the facts list none.
        Message.user(
            INCIDENT_HEADER + json.dumps(context.facts(lines=False), indent=1, default=str)
        ),
        _summary(context),
        *_failed_attempt(context),
        Message.user(
            render(
                "diagnose/context",
                plan=plan,
                allowed=", ".join(context.allowed) or "none: recommend no action",
                notes=f"Note: {'; '.join(notes)}." if notes else "",
                previous=previous_line(context),
            )
        ),
        Message.data("the incident's evidence lines", "\n".join(context.evidence) or "(none)"),
        Message.data("knowledge-base passages", passages or "(none found)"),
        Message.data("past incidents", incidents or "(none)"),
    ]
    if feedback:
        messages.append(Message.user(render("diagnose/retry", error=feedback)))
    return messages


def stub_draft(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in model's answer until the endpoint is given (D4): deterministic, from the
    incident's facts alone, and plainly labelled."""
    facts: dict[str, Any] = {}
    for message in request.messages:
        if message["content"].startswith(INCIDENT_HEADER):
            facts = json.loads(message["content"][len(INCIDENT_HEADER) :])
    allowed = list(facts.get("allowed_actions", []))
    known = bool(facts.get("known_fault"))
    return {
        "cause": (
            f"Stand-in model (stub): {facts.get('title') or 'the incident'}, as the matched "
            f"fault {facts.get('rule')} describes."
            if known
            else "Stand-in model (stub): no known fault describes this; a person should look."
        ),
        "steps": [f"Apply {code}, then check it was verified." for code in allowed]
        or ["Look at the evidence lines and the component's recent loads."],
        "risks": ["A stand-in answer: check it before approving."],
        "recommended_actions": allowed if known else [],
        "confidence": 0.7 if known else 0.4,
        "citations": sorted(facts.get("citation_ids", []))[:2],
    }


def _facts(request: ProviderRequest, header: str) -> Any:
    for message in request.messages:
        if message["content"].startswith(header):
            return json.loads(message["content"][len(header) :])
    return None


def _quoted(request: ProviderRequest, label: str) -> str:
    """The text of a quoted data block, as the gateway sent it."""
    begin = BEGIN.format(label=label)
    for message in request.messages:
        if begin in message["content"]:
            body = message["content"].split(begin, 1)[1].split(END, 1)[0]
            return "\n".join(line[2:] for line in body.splitlines() if line.startswith("> "))
    return ""


def stub_investigate(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in's loop: the log window, then similar incidents, then done."""
    asked = _facts(request, SO_FAR_HEADER) or []
    tools = [c["tool"] for c in asked]
    if "log_window" not in tools:
        return {
            "tool": "log_window",
            "arguments": {"minutes": 30},
            "reason": "Stub: lines around it.",
        }
    if "similar_incidents" not in tools:
        return {
            "tool": "similar_incidents",
            "arguments": {"text": _quoted(request, SUMMARY_LABEL)[:500]},
            "reason": "Stub: has this happened before?",
        }
    return {"tool": "done", "arguments": {}, "reason": "Stub: enough to explain it."}


def stub_explain(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in's explanation of an unknown anomaly: plainly labelled, never an action."""
    facts = _facts(request, INCIDENT_HEADER) or {}
    return {
        "cause": "Stand-in model (stub): no known fault explains this; a person should look.",
        "likely_causes": [
            {"cause": "Stand-in: the error in the first evidence line.", "evidence": ["e1"]}
        ],
        "timeline": [f"Stand-in: {_quoted(request, SUMMARY_LABEL) or 'the incident opened'}."],
        "steps": ["Look at the evidence lines and the log window.", "Ask the component's owner."],
        "risks": ["A stand-in answer: check it before acting."],
        "recommended_actions": [],
        "confidence": 0.3,
        "citations": sorted(facts.get("citation_ids", []))[:2],
    }


def stub_chat(request: ProviderRequest) -> dict[str, Any]:
    """The stand-in's chat turn: plainly labelled, it prepares a version from the facts."""
    return {
        "message": "Stand-in model (stub): I've prepared a new version with what you said.",
        "ready": True,
        "solution": stub_draft(request),
    }


STUB_RESPONDERS: dict[str, Callable[[ProviderRequest], Any]] = {
    CHAT_TASK: stub_chat,
    TASK: stub_draft,
    INVESTIGATE_TASK: stub_investigate,
    EXPLAIN_TASK: stub_explain,
}
