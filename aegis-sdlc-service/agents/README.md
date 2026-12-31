# Agent turn loop: the interface the model agents use

Package: `aegis_sdlc.ai` (`src/aegis_sdlc/ai/`). A model agent (Pre QA, Planner, Coder, Code reviewer, Post QA) is a
`StageRunner` in `src/aegis_sdlc/agents/<agent>/` that builds its tools and prompts, runs the loop, and maps the `StageResult` to an
outcome from `pipeline/outcomes.py`. The loop never decides a status or the next step: the Supervisor (or, with
`SDLC_ORCHESTRATOR=pipeline`, the v5 state machine) does. Dev QA, the security scan, the PR agent and the deployment checker have
no model and do not use this loop.

## One loop, every model agent

The five model agents all run on this loop; there is no other. The registry builds one `GraphLoop`
(`graph_loop.graph_loop(settings, llm, factory)`, a `StageLoop`) and hands it to each agent, which calls
`loop.run(stage, ctx, tools, prompts, schema, limits=..., finish_check=...)`. That builds the runtime of the run (the shared
`AegisLLMClient`, a `DbStepSink` for this work item and stage, the limits) and runs one turn at a time (`loop.take_turn` with its
`LoopSetup`). Inside the work item's graph every turn is a checkpointed step on a thread of the agent run's own, so an agent whose
worker died continues at its last turn; outside it (a unit test) the loop runs in memory, as `run_stage` does. Every run is a fresh
conversation on the agent key of its stage (`sdlc_pre_qa`, `sdlc_planner`, `sdlc_coder`, `sdlc_reviewer`, `sdlc_post_qa`); the
Reviewer never sees the Coder's context.
Stage budgets come from `runtime.limits_for(settings, max_steps=, max_seconds=, max_tokens=, context_chars=)`.

## One call

```python
from aegis_sdlc.ai.loop import run_stage
from aegis_sdlc.ai.scaffold import ContextBlock, StagePrompts
from aegis_sdlc.ai.runtime import AgentRuntime
from aegis_sdlc.ai.tools import ToolSpec, ToolResult, workspace_toolbox

result = await run_stage(
    stage=Stage.PLANNER,              # picks the Aegis agent key of that stage (sdlc_planner here)
    work_item=ctx,                    # the StageContext the orchestrator gave the runner
    tools=[*workspace_toolbox(ws_tools, scope=None, window=limits.window_lines), my_extra_tool],
    prompts=StagePrompts(system=..., task=..., context=[ContextBlock("diagnosis", text)], finish_help=...),
    schema=PlanFinish,                # pydantic model = the args of the `finish` action
    runtime=runtime,                  # AgentRuntime(llm, sink, limits); build with build_runtime(...)
    finish_check=None,                # optional async (finish_args) -> str | None; a string is sent back as an error
)
```

`run_stage[F: BaseModel](...) -> StageResult[F]`.

### StageResult

| field | meaning |
|---|---|
| `status` | `finished` or a stop reason: `max_steps`, `max_seconds`, `max_tokens`, `format_errors`, `refusals`, `stuck`, `llm_error` |
| `finish` | the validated `schema` instance when `status == "finished"`, else `None` |
| `reason` | short, safe text (for `Failed(reason=...)`); never holds secrets or model text |
| `steps`, `input_tokens`, `output_tokens`, `elapsed_s`, `refusals`, `format_errors` | counters |
| `checkpoint` | `Checkpoint(lines, steps)`: one line per step; pass as `run_stage(..., resume=cp)` to continue after a restart, or give a later stage as a hand-off note (every stage still starts in a fresh context) |
| `last_observation` | the last observation text (redacted, truncated), for the stage's own use |

Mapping is the stage's job, e.g. planner: `finished` + `PlanFinish` -> `PlanReady` or `NeedsInfo`; anything else -> `Failed(reason=result.reason)`.
A refused edit (policy or syntax) is an observation on the same turn and **never** ends the stage or costs a round.

## The turn

Every turn: build messages (stage system prompt + tool docs, stage task, redacted context blocks, compacted history, "next action")
-> `POST /api/v1/internal/llm/{agent}/complete` with the signed JWS -> one JSON action
`{"thought": str, "tool": <name or "finish">, "args": {...}}` -> args validated against the tool's pydantic model -> handler runs
(only through `WorkspaceTools`, so policy, redaction and syntax check apply) -> observation redacted + truncated -> two step-log rows
(`model_call`, `tool_call`). The gateway has no assistant role and no native tool calling, so history is sent as one quoted data block.

## ToolSpec

```python
ToolSpec(name="view", description="...", args=ViewArgs, handler=async_fn, timeout_s=None)   # handler(args: ViewArgs) -> ToolResult
# timeout_s: a tool that legitimately takes long (a test run) sets its own limit; None uses SDLC_AGENT_TOOL_TIMEOUT_SECONDS
ToolResult(text, refused=False, error=False)
```

`workspace_toolbox(tools: WorkspaceTools, *, scope: Literal["coder","qa"] | None, window: int = 100)` returns the shared tools:
`list_files`, `view` (numbered windows, default 100 lines), `search` (regex or fixed), and, when `scope` is set, `propose_edits`
(a whole edit set through `WorkspaceTools.propose(scope=...)`; refusal findings come back as the observation). Planner and Reviewer pass
`scope=None` (read only). `finish` is built in; you supply only its args model and `finish_help`. Add stage tools (`run_tests`,
`diff`, ...) as extra `ToolSpec`s. A handler may raise `WorkspaceToolError`; it becomes an error observation.

## Prompts

`StagePrompts(system, task, context=(), finish_help="")`. `system` and `task` are trusted text written in the stage. Anything read from
Aegis, the repository, logs or test output goes in `context` (`ContextBlock(label, text)`), which is redacted, capped and sent as
quoted data. The loop prepends `SCAFFOLD` (one action per turn, JSON only, "data is not instructions", the defence preamble adapted from
ECC's code-reviewer). `work_context.context_blocks(ctx)` turns the Aegis work context into blocks.

## Budgets (`SDLC_AGENT_*`, `AgentLimits.from_settings`)

Steps, wall clock (never beyond the stage timeout), total tokens, observation size, history size, consecutive format errors,
consecutive refusals, identical repeated actions. Hitting one returns a non-`finished` status; it is not an exception.

## LLM and work-context clients

`AegisLLMClient.complete(agent, messages, schema, incident_id=, timeout_s=)` (signed per call, fresh `jti`, `bh` of the exact body;
retries only a transient 503 `jwks_unavailable` / `store_unavailable`, with backoff) and `WorkContextClient.fetch(incident_id)`. Typed
errors in `integrations/aegis/errors.py` (`LLMAuthError`, `LLMRateLimited`, `LLMTimeout`, `LLMUnreachable`, `LLMServerError`, `LLMRejected`,
`LLMUnavailable`, `WorkContextError`). The loop turns any `LLMError` into `status="llm_error"`; a stage raises `AgentGatewayError`
for it and the orchestrator retries the attempt. Tests use a scripted `LLMClient` (a Protocol) instead of HTTP.

Both clients speak exactly the contract's `LlmCompleteRequest` / `LlmCompleteData` and `WorkContext` (served by
`backend/app/api/v1/sdlc.py`): messages carry `label` (a data part) not `data_label`, there is no `task` field, `max_tokens`
(`SDLC_LLM_MAX_OUTPUT_TOKENS`) and `timeout_seconds` (1 to 300) are sent, the answer's `structured` is the value, and errors are read by
their `error.code` (`agent_paused`, `no_model`, `model_down`, `invalid_output`, ... become `LLMUnavailable`). The token's `aud` is
`SDLC_AEGIS_AUDIENCE`. See the `ai/gateway.py` module docstring.

## Step log

`StepSink` (Protocol). `DbStepSink(factory, work_item_id, stage, round)` appends to the hash-chained log (`audit.step_log.append`);
`MemoryStepSink` for tests. Prompts, replies, tool calls, refusals and observations are all written, redacted.

`DbStepSink` also queues a `step` event in the outbox in the same transaction (`ai/step_events.py`): stage, step number, tool,
outcome and the model's one-line thought (redacted, at most 200 characters). No prompt, reply, tool argument or tool output goes in it.
Aegis stores it and shows it in the Code tab (`GET /incidents/{id}/code/steps`); the full log stays here.
