"""The agent turn loop (blueprint section 6, story 09).

Loop shape adapted from mini-swe-agent (MIT): one action per turn, parsed from the reply, step and budget limits,
and format errors sent back to the model as observations. The windowed tools are in `tools.py` (SWE-agent's
design). Session state and checkpoints between stages follow the idea of explicit states and resumable
sessions (gsd-core debug-session-manager, gstack /captain): a run ends in one named state, and its compact
`Checkpoint` can be handed to a later run. See `THIRD_PARTY_NOTICES.d/loop.md`; no upstream code is copied
verbatim.

The loop owns no status transitions: it returns a `StageResult` and the stage maps it to an outcome.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.ai.gateway import LLMClient, LLMMessage, agent_key_for
from aegis_sdlc.ai.runtime import AgentLimits, AgentRuntime, StepEntry, build_runtime
from aegis_sdlc.ai.scaffold import ContextBlock, StagePrompts, render_system
from aegis_sdlc.ai.tools import FINISH, ToolResult, ToolSpec
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.errors import LLMError, LLMRateLimited
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.tools import WorkspaceToolError

type StopStatus = Literal[
    "finished",
    "max_steps",
    "max_seconds",
    "max_tokens",
    "format_errors",
    "refusals",
    "stuck",
    "llm_error",
]
type FinishCheck[F: BaseModel] = Callable[[F], Awaitable[str | None]]

_CHARS_PER_TOKEN = 4
_LOG_MESSAGE_CHARS = 20_000
_LOG_OBSERVATION_CHARS = 4000
_LOG_ARGS_CHARS = 20_000
_ONE_LINE_CHARS = 160
_RECENT_ARGS_CHARS = 1500


@dataclass(frozen=True)
class Checkpoint:
    """A compact record of what a run did, one line per step. Pass it as `resume` to continue after a restart,
    or to a later stage as a hand-off note (each stage still starts with a fresh context)."""

    lines: tuple[str, ...] = ()
    steps: int = 0


@dataclass(frozen=True)
class StageResult[F: BaseModel]:
    """How a run ended. `status == "finished"` means `finish` holds the validated `finish` arguments."""

    stage: Stage
    status: StopStatus
    reason: str
    finish: F | None = None
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    elapsed_s: float = 0.0
    refusals: int = 0
    format_errors: int = 0
    last_observation: str = ""
    checkpoint: Checkpoint = field(default_factory=Checkpoint)
    # the model alias Aegis reported on the last answer (empty when there was none)
    model: str = ""

    @property
    def finished(self) -> bool:
        """True when the model called `finish` with valid arguments."""
        return self.status == "finished"


class _Action(BaseModel):
    model_config = ConfigDict(extra="ignore")

    thought: str = ""
    tool: str
    args: dict[str, JsonValue] = {}


@dataclass
class _Step:
    n: int
    thought: str
    tool: str
    args: str
    observation: str
    flag: str = ""


@dataclass
class _State:
    steps: list[_Step] = field(default_factory=list)
    older: list[str] = field(default_factory=list)
    n: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    format_errors: int = 0
    refusals: int = 0
    total_refusals: int = 0
    total_format_errors: int = 0
    repeats: int = 0
    last_key: str = ""
    last_observation: str = ""
    flagged_lines: int = 0
    model: str = ""
    rate_limit_waits: int = 0


# A stage waits out at most this many 429s (each at most `_MAX_RATE_LIMIT_WAIT_S`); a 429 was refused before any model
# ran, so asking again is safe. More of them, or a wait that does not fit in the time left, ends the stage as
# `llm_error`. Timeouts are not retried here (see `LLMTimeout`: the model may still be working on the first call).
_FINISH_NUDGE_STEPS = 3
# the stops that get one finish-only turn first (not budgets of time or tokens, and not an unusable model)
_FORCE_FINISH_ON: frozenset[str] = frozenset({"stuck", "max_steps"})
_FORCE_FINISH_MIN_SECONDS = 5.0
_MAX_RATE_LIMIT_WAITS = 3
_MAX_RATE_LIMIT_WAIT_S = 60.0
_DEFAULT_RATE_LIMIT_WAIT_S = 5.0


def _retry_wait(exc: LLMError, state: _State, remaining_s: float) -> float | None:
    """Seconds to wait before asking the model again, or None when the error ends the stage."""
    if isinstance(exc, LLMRateLimited) and state.rate_limit_waits < _MAX_RATE_LIMIT_WAITS:
        wait = min(exc.retry_after or _DEFAULT_RATE_LIMIT_WAIT_S, _MAX_RATE_LIMIT_WAIT_S)
        if wait + 1.0 < remaining_s:
            state.rate_limit_waits += 1
            return wait
    return None


_THOUGHT: dict[str, JsonValue] = {"type": "string", "maxLength": 2000}
# Aegis refuses a schema over 32 KB; well below that the loose schema is used instead
_MAX_ACTION_SCHEMA_CHARS = 24_000


def action_schema(
    tool_names: Sequence[str],
    *,
    tool_args: Mapping[str, type[BaseModel]] | None = None,
) -> dict[str, JsonValue]:
    """The JSON Schema every reply must match: one action per turn.

    With `tool_args` (each tool's argument model, `finish` included) it is one branch per tool, so a model behind
    structured output (Aegis sends `response_format: json_schema`, which vLLM enforces while decoding) cannot leave out
    a required argument. Seen live: the Coder sent `view` without `path` five times while saying it would add it.
    Without them, or when the schema would be too large, `args` is any object and the loop's format errors teach.
    """
    names: list[JsonValue] = [*tool_names, FINISH]
    loose: dict[str, JsonValue] = {
        "type": "object",
        "properties": {
            "thought": _THOUGHT,
            "tool": {"type": "string", "enum": names},
            "args": {"type": "object"},
        },
        "required": ["thought", "tool", "args"],
        "additionalProperties": False,
    }
    if not tool_args:
        return loose
    defs: dict[str, JsonValue] = {}
    branches: list[JsonValue] = []
    for name in [*tool_names, FINISH]:
        model = tool_args.get(name)
        if model is None:
            return loose
        args = model.model_json_schema()
        # pydantic's refs point at the root (#/$defs/...): the shared definitions move to the top of the whole schema
        nested = args.pop("$defs", {})
        if isinstance(nested, dict):
            defs.update(nested)
        branches.append(
            {
                "type": "object",
                "properties": {"thought": _THOUGHT, "tool": {"const": name}, "args": args},
                "required": ["thought", "tool", "args"],
                "additionalProperties": False,
            }
        )
    strict: dict[str, JsonValue] = {"anyOf": branches}
    if defs:
        strict["$defs"] = defs
    if len(json.dumps(strict, separators=(",", ":"))) > _MAX_ACTION_SCHEMA_CHARS:
        return loose
    return strict


def clip(text: str, limit: int) -> str:
    """Cut `text` to about `limit` characters keeping the start and the end, and say how much was left out."""
    if len(text) <= limit:
        return text
    head = int(limit * 0.7)
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} characters omitted ...]\n{text[-tail:]}"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _one_line(step: _Step) -> str:
    result = clip(" ".join(step.observation.split()), _ONE_LINE_CHARS)
    return f"step {step.n}: {step.tool}({clip(step.args, 100)}) -> {result}"


def _render_history(state: _State, limits: AgentLimits) -> str:
    """Older steps as one line each, the most recent in full, all within `history_chars`."""
    cut = len(state.steps) - limits.recent_steps
    if cut > 0:
        # a step moves to `older` once, in order
        state.older.extend(_one_line(step) for step in state.steps[:cut])
        del state.steps[:cut]
    recent = list(state.steps)
    older = list(state.older)
    per_obs = max(500, limits.history_chars // (2 * max(1, len(recent))))

    def full(step: _Step) -> str:
        return (
            f"--- step {step.n} ---\nthought: {step.thought}\ncall: {step.tool} "
            f"{clip(step.args, _RECENT_ARGS_CHARS)}\nobservation:\n{clip(step.observation, per_obs)}"
            + (f"\nnote: {step.flag}" if step.flag else "")
        )

    recent_text = "\n".join(full(s) for s in recent)
    while older and sum(len(x) + 1 for x in older) + len(recent_text) > limits.history_chars:
        older.pop(0)
    parts: list[str] = []
    if len(older) < len(state.older):
        parts.append(f"[{len(state.older) - len(older)} earlier steps not shown]")
    if older:
        parts.append("Earlier steps (one line each):\n" + "\n".join(older))
    if recent_text:
        parts.append("Recent steps:\n" + recent_text)
    return "\n\n".join(parts)


def _budget_stop(state: _State, limits: AgentLimits, started: float) -> tuple[StopStatus, str] | None:
    if state.n >= limits.max_steps:
        return "max_steps", f"step budget of {limits.max_steps} used"
    if time.monotonic() - started >= limits.max_seconds - 1:
        return "max_seconds", f"time budget of {int(limits.max_seconds)} s used"
    if state.tokens_in + state.tokens_out >= limits.max_tokens:
        return "max_tokens", f"token budget of {limits.max_tokens} used"
    if state.format_errors >= limits.max_format_errors:
        return "format_errors", f"{state.format_errors} unusable replies in a row"
    if state.refusals >= limits.max_refusals:
        return "refusals", f"{state.refusals} refused actions in a row"
    if state.repeats >= limits.max_repeats:
        return "stuck", f"the same action {state.repeats} times in a row"
    return None


def _context_messages(blocks: Sequence[ContextBlock], limits: AgentLimits) -> list[LLMMessage]:
    """Redact and cap the stage's data blocks; the budget is shared, so a long block cannot crowd out the rest."""
    each = max(500, limits.context_chars // max(1, len(blocks)))
    return [
        LLMMessage("user", clip(policy.redact(b.text), each), data_label=f"context:{b.label}") for b in blocks
    ]


def _messages(
    system: str,
    prompts: StagePrompts,
    context: list[LLMMessage],
    history: str,
    state: _State,
    limits: AgentLimits,
) -> list[LLMMessage]:
    messages = [LLMMessage("system", system), LLMMessage("user", prompts.task.strip()), *context]
    if history:
        messages.append(LLMMessage("user", history, data_label="history"))
    left = limits.max_steps - state.n
    # seen live: a Reviewer that had verified everything kept looking again until the step budget ran out, so the
    # last steps say plainly that it is time to finish
    hurry = (
        f' Only {left} step(s) left: call "{FINISH}" now with what you have, unless one more tool call is essential.'
        if left <= _FINISH_NUDGE_STEPS
        else ""
    )
    messages.append(
        LLMMessage(
            "user",
            f"Step {state.n + 1} of at most {limits.max_steps} ({left} left). Reply with the next action as one JSON "
            f'object {{"thought", "tool", "args"}}. Call "{FINISH}" as soon as the work is done.{hurry}',
        )
    )
    return messages


def _log_messages(messages: Sequence[LLMMessage], first: bool) -> list[JsonValue]:
    out: list[JsonValue] = []
    for m in messages:
        if not first and m.data_label and m.data_label.startswith("context:"):
            out.append({"label": m.data_label, "sha256": _sha(m.content), "chars": len(m.content)})
        else:
            out.append(
                {
                    "role": m.role,
                    "label": m.data_label,
                    "content": clip(policy.redact(m.content), _LOG_MESSAGE_CHARS),
                }
            )
    return out


def _problems(exc: ValidationError) -> str:
    rows = [f"{'.'.join(str(p) for p in e['loc']) or 'args'}: {e['msg']}" for e in exc.errors()[:6]]
    return "; ".join(rows)


def _signature(args: type[BaseModel], sent: Mapping[str, JsonValue] | object) -> str:
    """The arguments a tool takes, and the ones sent that it does not: a model that repeats a bad call (seen live: a
    `search` with `path` and no `pattern`, five times) usually needs the signature, not only the missing field."""
    fields = [
        f"{name} (required)" if info.is_required() else name for name, info in args.model_fields.items()
    ]
    text = f"It takes: {', '.join(fields) or 'no arguments'}."
    if isinstance(sent, Mapping):
        unknown = sorted(str(key) for key in sent if key not in args.model_fields)
        if unknown:
            text += f" Not arguments of it: {', '.join(unknown)}."
    return text


async def _run_tool(spec: ToolSpec, args: BaseModel, timeout_s: float) -> ToolResult:
    try:
        return await asyncio.wait_for(spec.handler(args), timeout=timeout_s)
    except WorkspaceToolError as exc:
        return ToolResult(f"error: {exc}", error=True)
    except TimeoutError:
        return ToolResult(f"error: the tool took longer than {int(timeout_s)} s", error=True)
    except Exception as exc:
        # the message could hold paths or secrets from the sandbox: only the class name goes back
        return ToolResult(f"error: the tool failed ({type(exc).__name__})", error=True)


def _tokens(completion_in: int | None, completion_out: int | None, sent: int, reply: str) -> tuple[int, int]:
    return (
        completion_in if completion_in is not None else sent // _CHARS_PER_TOKEN,
        completion_out if completion_out is not None else len(reply) // _CHARS_PER_TOKEN,
    )


@dataclass(frozen=True)
class LoopSetup[F: BaseModel]:
    """What a run of the loop works with, fixed for the whole run (built once by `loop_setup`)."""

    stage: Stage
    work_item: StageContext
    prompts: StagePrompts
    schema: type[F]
    runtime: AgentRuntime
    finish_check: FinishCheck[F] | None
    agent: str
    names: tuple[str, ...]
    by_name: Mapping[str, ToolSpec]
    system: str
    reply_schema: dict[str, JsonValue]
    finish_only: dict[str, JsonValue]
    context: list[LLMMessage]


def loop_setup[F: BaseModel](
    stage: Stage,
    work_item: StageContext,
    tools: Sequence[ToolSpec],
    prompts: StagePrompts,
    schema: type[F],
    runtime: AgentRuntime,
    finish_check: FinishCheck[F] | None = None,
) -> LoopSetup[F]:
    """Check the tools and build what every turn of the run uses.

    Raises:
        ValueError: A tool is named `finish`, names repeat, or the stage has no model agent.
    """
    names = [t.name for t in tools]
    if FINISH in names or len(set(names)) != len(names):
        raise ValueError("tool names must be unique and not 'finish'")
    return LoopSetup(
        stage=stage,
        work_item=work_item,
        prompts=prompts,
        schema=schema,
        runtime=runtime,
        finish_check=finish_check,
        agent=agent_key_for(stage),
        names=tuple(names),
        by_name={t.name: t for t in tools},
        system=render_system(prompts, tools, schema),
        reply_schema=action_schema(names, tool_args={**{t.name: t.args for t in tools}, FINISH: schema}),
        # Seen live: a Reviewer that had verified everything ("I have verified the fix...") chose `view` again until
        # the stuck or step limit ended the stage. Before such a stop the model gets one last turn whose schema allows
        # only `finish` (structured output makes it answer in that shape); the stage's own finish_check still applies.
        finish_only=action_schema([], tool_args={FINISH: schema}),
        context=_context_messages(prompts.context, runtime.limits),
    )


@dataclass
class LoopProgress:
    """Where a run of the loop is between turns: its state, the steps it started with (a resumed run), the seconds
    its turns took, and whether its finish-only turn was used. It can be kept as JSON (a checkpoint)."""

    state: _State
    base_steps: int = 0
    elapsed: float = 0.0
    forced: bool = False

    @classmethod
    def fresh(cls, resume: Checkpoint | None = None) -> LoopProgress:
        """A new run, shown a previous run's checkpoint as earlier steps when there is one."""
        state = _State(older=list(resume.lines) if resume else [])
        state.n = resume.steps if resume else 0
        return cls(state=state, base_steps=state.n)

    def dump(self) -> dict[str, JsonValue]:
        data: dict[str, JsonValue] = json.loads(json.dumps(dataclasses.asdict(self.state)))
        return {"state": data, "base_steps": self.base_steps, "elapsed": self.elapsed, "forced": self.forced}

    @classmethod
    def load(cls, data: Mapping[str, JsonValue]) -> LoopProgress:
        raw = data.get("state")
        fields = dict(raw) if isinstance(raw, dict) else {}
        raw_steps = fields.pop("steps", [])
        steps = raw_steps if isinstance(raw_steps, list) else []
        state = _State(**fields)  # type: ignore[arg-type]
        state.steps = [_Step(**s) for s in steps if isinstance(s, dict)]  # type: ignore[arg-type]
        elapsed = data.get("elapsed")
        base = data.get("base_steps")
        return cls(
            state=state,
            base_steps=base if isinstance(base, int) else 0,
            elapsed=float(elapsed) if isinstance(elapsed, (int, float)) else 0.0,
            forced=bool(data.get("forced")),
        )


@dataclass(frozen=True)
class TurnEnd[F: BaseModel]:
    """How the run ended on a turn: a budget or model stop, or `finished` with the validated `finish` arguments."""

    status: StopStatus
    reason: str
    finish: F | None = None


async def record_start[F: BaseModel](setup: LoopSetup[F], progress: LoopProgress) -> None:
    """The step-log entry that opens a run."""
    limits = setup.runtime.limits
    await setup.runtime.sink.record(
        StepEntry(
            StepKind.DECISION,
            "stage_start",
            f"{setup.stage.value} agent loop starts",
            {
                "agent": setup.agent,
                "round": setup.work_item.round,
                "tools": list(setup.names),
                "resumed_steps": progress.base_steps,
            },
            {"limits": {"max_steps": limits.max_steps, "max_seconds": limits.max_seconds}},
        )
    )


async def take_turn[F: BaseModel](setup: LoopSetup[F], progress: LoopProgress) -> TurnEnd[F] | None:
    """One turn: check the budgets, ask the model, act on its reply. Updates `progress`; returns how the run ended,
    or None when it goes on (a rate limit waited out counts as a turn without a step)."""
    s = progress.state
    limits = setup.runtime.limits
    runtime = setup.runtime
    began = time.monotonic()
    stop = _budget_stop(s, limits, began - progress.elapsed)
    force = False
    if stop is not None:
        time_left = limits.max_seconds - progress.elapsed
        # only after a step of this run: a resumed run with no budget left has nothing new to finish on
        took_a_step = s.n > progress.base_steps
        if (
            progress.forced
            or not took_a_step
            or stop[0] not in _FORCE_FINISH_ON
            or time_left < _FORCE_FINISH_MIN_SECONDS
        ):
            return TurnEnd(stop[0], stop[1])
        progress.forced = force = True
        await runtime.sink.record(
            StepEntry(
                StepKind.DECISION,
                "finish_forced",
                f"{stop[1]}: one last turn that can only finish",
                {"step": s.n + 1},
                {},
            )
        )
    messages = _messages(setup.system, setup.prompts, setup.context, _render_history(s, limits), s, limits)
    if force and stop is not None:
        messages.append(
            LLMMessage("user", f'You must finish now ({stop[1]}). Reply with "{FINISH}" and your result.')
        )
    remaining = limits.max_seconds - progress.elapsed
    sent = sum(len(m.content) for m in messages)
    try:
        completion = await runtime.llm.complete(
            setup.agent,
            messages,
            setup.finish_only if force else setup.reply_schema,
            incident_id=setup.work_item.work_item.incident_id,
            timeout_s=max(1.0, min(limits.llm_timeout_s, remaining)),
        )
    except LLMError as exc:
        wait = _retry_wait(exc, s, remaining)
        await runtime.sink.record(
            StepEntry(
                StepKind.MODEL_CALL,
                f"llm_{exc.code}",
                exc.message if wait is None else f"{exc.message}; trying again in {wait:.0f} s",
                {"step": s.n + 1, "agent": setup.agent, "chars": sent},
                {},
            )
        )
        if wait is None:
            progress.elapsed += time.monotonic() - began
            return TurnEnd("llm_error", f"llm_{exc.code}")
        # a rate limit or one slow answer is not a failure of the stage: wait and ask again
        await asyncio.sleep(wait)
        progress.elapsed += time.monotonic() - began
        return None
    s.n += 1
    reply = json.dumps(completion.value, ensure_ascii=False, sort_keys=True)
    tin, tout = _tokens(completion.input_tokens, completion.output_tokens, sent, reply)
    s.tokens_in += tin
    s.tokens_out += tout
    await runtime.sink.record(
        StepEntry(
            StepKind.MODEL_CALL,
            "reply",
            f"model {completion.model}" if completion.model else "model reply",
            {
                "step": s.n,
                "agent": setup.agent,
                "messages": _log_messages(messages, first=s.n - progress.base_steps == 1),
            },
            {
                "reply": clip(policy.redact(reply), _LOG_MESSAGE_CHARS),
                "input_tokens": tin,
                "output_tokens": tout,
                "attempts": completion.attempts,
                "model": completion.model,
                "flagged_lines": completion.flagged_lines,
            },
        )
    )
    s.flagged_lines += completion.flagged_lines
    s.model = completion.model or s.model
    done = await _handle_reply(s, completion.value, setup.by_name, setup.schema, setup.finish_check, runtime)
    progress.elapsed += time.monotonic() - began
    if done is not None:
        return TurnEnd("finished", "finished", done)
    return None


def stage_result[F: BaseModel](
    setup: LoopSetup[F], progress: LoopProgress, end: TurnEnd[F]
) -> StageResult[F]:
    """The run's result, with its compact checkpoint."""
    s = progress.state
    return StageResult(
        stage=setup.stage,
        status=end.status,
        reason=end.reason,
        finish=end.finish,
        steps=s.n,
        input_tokens=s.tokens_in,
        output_tokens=s.tokens_out,
        elapsed_s=round(progress.elapsed, 2),
        refusals=s.total_refusals,
        format_errors=s.total_format_errors,
        last_observation=s.last_observation,
        checkpoint=Checkpoint(lines=(*s.older, *(_one_line(x) for x in s.steps)), steps=s.n),
        model=s.model,
    )


async def record_end[F: BaseModel](setup: LoopSetup[F], progress: LoopProgress, end: TurnEnd[F]) -> None:
    """The step-log entry that closes a run."""
    s = progress.state
    await setup.runtime.sink.record(
        StepEntry(
            StepKind.DECISION,
            f"stage_{end.status}",
            end.reason,
            {"agent": setup.agent, "round": setup.work_item.round},
            {
                "steps": s.n,
                "input_tokens": s.tokens_in,
                "output_tokens": s.tokens_out,
                "elapsed_s": round(progress.elapsed, 2),
                "refusals": s.total_refusals,
                "format_errors": s.total_format_errors,
            },
        )
    )


async def run_stage[F: BaseModel](
    stage: Stage,
    work_item: StageContext,
    tools: Sequence[ToolSpec],
    prompts: StagePrompts,
    schema: type[F],
    runtime: AgentRuntime,
    *,
    finish_check: FinishCheck[F] | None = None,
    resume: Checkpoint | None = None,
) -> StageResult[F]:
    """Run one stage's think, act, observe loop until it finishes or a budget stops it.

    Each turn is `take_turn`, which `ai.graph_loop` also runs as a checkpointed graph step.

    Args:
        stage: The stage; selects the Aegis agent (`sdlc_pre_qa`, `sdlc_planner`, `sdlc_coder`, `sdlc_reviewer`, `sdlc_post_qa`).
        work_item: The stage context from the orchestrator (used for the step log and the log's task name).
        tools: The tools the model may call (`finish` is added by the loop).
        prompts: The stage's prompts and untrusted context blocks.
        schema: Pydantic model of the `finish` arguments.
        runtime: Model client, step sink and budgets.
        finish_check: Optional stage rule run on valid `finish` arguments; a returned string is sent back to
            the model as an error and the loop goes on.
        resume: A previous run's checkpoint, shown as earlier steps (a fresh context otherwise).

    Returns:
        A `StageResult`. Budgets, an unusable model and a stuck model end the run with a non-`finished`
        status; they never raise. Cancellation (`asyncio.CancelledError`) propagates.

    Raises:
        ValueError: A tool is named `finish`, names repeat, or the stage has no model agent.
    """
    setup = loop_setup(stage, work_item, tools, prompts, schema, runtime, finish_check)
    progress = LoopProgress.fresh(resume)
    await record_start(setup, progress)
    while (end := await take_turn(setup, progress)) is None:
        pass
    await record_end(setup, progress, end)
    return stage_result(setup, progress, end)


async def _handle_reply[F: BaseModel](
    state: _State,
    value: JsonValue,
    by_name: Mapping[str, ToolSpec],
    schema: type[F],
    finish_check: FinishCheck[F] | None,
    runtime: AgentRuntime,
) -> F | None:
    """Apply one model reply: record an observation, or return the validated `finish` arguments."""
    limits = runtime.limits
    try:
        action = _Action.model_validate(value)
    except ValidationError:
        await _observe(
            state,
            runtime,
            "?",
            "{}",
            "",
            "format error: reply must be an object with thought, tool, args",
            "format",
        )
        return None
    args_text = clip(json.dumps(action.args, ensure_ascii=False, sort_keys=True), _LOG_ARGS_CHARS)
    key = f"{action.tool}:{_sha(args_text)}"
    state.repeats = state.repeats + 1 if key == state.last_key else 0
    state.last_key = key
    if action.tool == FINISH:
        return await _finish(state, action, args_text, schema, finish_check, runtime)
    spec = by_name.get(action.tool)
    if spec is None:
        text = f"format error: unknown tool {action.tool!r}. Tools: {', '.join([*by_name, FINISH])}"
        await _observe(state, runtime, action.tool, args_text, action.thought, text, "format")
        return None
    try:
        parsed = spec.args.model_validate(action.args)
    except ValidationError as exc:
        text = f"format error: bad arguments for {spec.name}: {_problems(exc)}. {_signature(spec.args, action.args)}"
        await _observe(state, runtime, action.tool, args_text, action.thought, text, "format")
        return None
    outcome = await _run_tool(spec, parsed, spec.timeout_s or limits.tool_timeout_s)
    note = (
        f'this exact call was just made and its answer is above: if you have what you need, call "{FINISH}" now; '
        "otherwise do something different"
        if state.repeats >= max(1, limits.max_repeats - 2)
        else ""
    )
    await _observe(
        state,
        runtime,
        spec.name,
        args_text,
        action.thought,
        outcome.text,
        "refused" if outcome.refused else "ok",
        note,
    )
    return None


async def _finish[F: BaseModel](
    state: _State,
    action: _Action,
    args_text: str,
    schema: type[F],
    finish_check: FinishCheck[F] | None,
    runtime: AgentRuntime,
) -> F | None:
    try:
        parsed = schema.model_validate(action.args)
    except ValidationError as exc:
        text = (
            f"format error: bad arguments for {FINISH}: {_problems(exc)}. {_signature(schema, action.args)}"
        )
        await _observe(state, runtime, FINISH, args_text, action.thought, text, "format")
        return None
    problem = await finish_check(parsed) if finish_check is not None else None
    if problem is not None:
        await _observe(
            state, runtime, FINISH, args_text, action.thought, f"not finished yet: {problem}", "refused"
        )
        return None
    await runtime.sink.record(
        StepEntry(
            StepKind.TOOL_CALL,
            "finish",
            clip(policy.redact(action.thought), 500),
            {"step": state.n, "tool": FINISH, "args": clip(policy.redact(args_text), _LOG_ARGS_CHARS)},
            {},
        )
    )
    return parsed


async def _observe(
    state: _State,
    runtime: AgentRuntime,
    tool: str,
    args_text: str,
    thought: str,
    text: str,
    kind: Literal["ok", "refused", "format"],
    note: str = "",
) -> None:
    """Redact and cap an observation, update the counters, log it and add the step to the history."""
    limits = runtime.limits
    observation = clip(policy.redact(text), limits.observation_chars)
    state.format_errors = state.format_errors + 1 if kind == "format" else 0
    state.refusals = state.refusals + 1 if kind == "refused" else 0
    state.total_format_errors += kind == "format"
    state.total_refusals += kind == "refused"
    state.last_observation = observation
    shown_args = clip(policy.redact(args_text), _LOG_ARGS_CHARS)
    state.steps.append(_Step(state.n, clip(policy.redact(thought), 500), tool, shown_args, observation, note))
    await runtime.sink.record(
        StepEntry(
            StepKind.TOOL_CALL,
            kind,
            clip(policy.redact(thought), 500),
            {"step": state.n, "tool": tool, "args": shown_args},
            {"observation": clip(observation, _LOG_OBSERVATION_CHARS), "refused": kind == "refused"},
        )
    )


class StageLoop(Protocol):
    """What a stage needs from the loop: run one stage's turn loop. Tests pass a scripted implementation."""

    async def run[F: BaseModel](
        self,
        stage: Stage,
        ctx: StageContext,
        tools: Sequence[ToolSpec],
        prompts: StagePrompts,
        schema: type[F],
        *,
        limits: AgentLimits | None = None,
        finish_check: FinishCheck[F] | None = None,
    ) -> StageResult[F]:
        """Run the stage to `finish` or a stop; never raises for a budget or an unusable model."""
        ...


@dataclass(frozen=True)
class DefaultLoop:
    """The production `StageLoop`: the shared Aegis client, the shared limits, steps into the step log and outbox.

    Every run is a fresh conversation (no context is carried from another stage), on the agent key of the stage.
    """

    settings: Settings
    llm: LLMClient
    factory: async_sessionmaker[AsyncSession]

    async def run[F: BaseModel](
        self,
        stage: Stage,
        ctx: StageContext,
        tools: Sequence[ToolSpec],
        prompts: StagePrompts,
        schema: type[F],
        *,
        limits: AgentLimits | None = None,
        finish_check: FinishCheck[F] | None = None,
    ) -> StageResult[F]:
        """Build the runtime of this run and call `run_stage`."""
        runtime = build_runtime(
            self.settings,
            self.llm,
            self.factory,
            work_item_id=ctx.work_item.id,
            stage=stage.value,
            round=ctx.round,
            limits=limits,
        )
        return await run_stage(stage, ctx, tools, prompts, schema, runtime, finish_check=finish_check)


def default_loop(
    settings: Settings, llm: LLMClient, factory: async_sessionmaker[AsyncSession]
) -> DefaultLoop:
    """The loop the registry hands to the Planner, QA, Coder and Reviewer."""
    return DefaultLoop(settings, llm, factory)
