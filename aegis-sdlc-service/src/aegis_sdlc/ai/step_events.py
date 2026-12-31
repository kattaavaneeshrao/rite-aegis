"""The `step` event: one short line per loop step, sent to the client through the outbox.

It is a progress note for the console's Code tab, not the step log: the model's prompts, replies, tool arguments and
tool output never go into it. Only the stage, the step number, the tool name, how the step ended and the model's
one-line `thought` (redacted, cut) do. The full, hash-chained record stays in the service's step log.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aegis_sdlc.core.domain import StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.workspace import policy

if TYPE_CHECKING:
    from aegis_sdlc.ai.runtime import StepEntry

SUMMARY_CHARS = 200
_TOOL_OUTCOMES = frozenset({"ok", "refused", "format", "finish"})


def _line(text: str) -> str:
    return " ".join(policy.redact(text).split())[:SUMMARY_CHARS]


def step_event_data(stage: str, entry: StepEntry) -> dict[str, JsonValue] | None:
    """The `data` of the `step` event for a loop entry, or None when the entry is not worth a note.

    Args:
        stage: Stage name (`planner`, `qa`, `coder`, `reviewer`).
        entry: What the loop recorded (already redacted).
    """
    step = entry.input.get("step")
    if entry.kind is StepKind.TOOL_CALL and entry.decision in _TOOL_OUTCOMES:
        tool = entry.input.get("tool")
        return {
            "stage": stage,
            "step": step if isinstance(step, int) else 0,
            "tool": tool if isinstance(tool, str) else None,
            "outcome": entry.decision,
            "summary": _line(entry.rationale),
        }
    if entry.kind is StepKind.DECISION and entry.decision.startswith("stage_"):
        return {
            "stage": stage,
            "step": 0,
            "tool": None,
            "outcome": entry.decision.removeprefix("stage_"),
            "summary": _line(entry.rationale),
        }
    if entry.kind is StepKind.MODEL_CALL and entry.decision.startswith("llm_"):
        return {
            "stage": stage,
            "step": step if isinstance(step, int) else 0,
            "tool": None,
            "outcome": entry.decision,
            "summary": _line(entry.rationale),
        }
    return None
