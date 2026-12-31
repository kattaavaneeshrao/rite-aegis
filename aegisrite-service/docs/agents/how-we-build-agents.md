# How we build agents

Owner-approved standard. Read this before adding or changing an agent in `backend/app`.

## The standard

| Concern | Rule |
| --- | --- |
| Orchestration (schedules, retries, durability, fan-out) | **Temporal**, always. |
| An agent that reasons in a loop with tools | **LangGraph**. Reference: the Diagnose agent, `app/solution/graph.py`. |
| An agent that makes one decision | **Plain code + one structured model call**, through `app.ai.structured.structured_call`. |
| Every model call | Through the AI model gateway, `app/ai/gateway.py` (`LLMGateway`). Never a provider SDK directly. |
| The SDLC coding agents (separate repo) | Keep their own sandboxed loop. Out of scope here. |

LangGraph is a library for the reasoning loop only. It never replaces Temporal: durability, timeouts and
retries belong to the Temporal activity that runs the graph, and LangGraph's checkpointer is not used.

## Which pattern to use

Ask: does the model choose its next step based on what an earlier step found?

- **No** (one prompt in, one answer out, checked in code): plain code. Build messages, call
  `structured_call`, map the answer to a result. Do not use a graph for this; it adds nothing.
- **Yes** (the model picks tools, reads results, decides whether to go on): a LangGraph graph
  with an `investigate <-> tool` loop and a terminal node (`explain`, `respond`, `write`).
- **Fixed pipeline of several calls** (gather, then draft, then judge) with no model-driven
  choice: plain code in an activity, or a graph if it branches (Diagnose's `route`).

## Classification

| Agent | Where | Shape today | Meets the standard |
| --- | --- | --- | --- |
| Detect | `app/detection/agent.py`, `DetectionWorkflow` | Plain code, one structured call, validated against the rule list and entity. | Yes. Now on `structured_call`. |
| Diagnose | `app/solution/` (`graph.py`, `activities.py`, `workflow.py`) | LangGraph: gather, route, `investigate <-> tool`, explain / respond. Inside a Temporal activity. | Yes. The reference. |
| Decision / Planning | `app/remediation/planning.py`, `fit.py` | Plain code, one structured call (plan; plan fit), validated against the catalog. The decision gate is code. | Yes. Now on `structured_call`. |
| Verify | `app/verify/` (`checks.py` by code, `fix_record.py`) | Checks are plain code. The fix record is one structured call. Temporal workflow. | Yes. Fix record now on `structured_call`. |
| Oversight (per-decision review) | `app/oversight/review.py`, `OversightReviewWorkflow` | Plain code, one structured call per decision. It does not loop. | Yes. Moved onto `structured_call` (adds a code check and one retry; results unchanged). |
| Oversight (queue, watch, 7-day review) | `app/oversight/decisions.py`, `oversight_watch` | Code and schedules. No model loop. | Yes. |
| Audit | `app/oversight/audit_review.py`, `AuditReviewWorkflow` | Plain code, one structured call over a sample. | Pattern yes. Gap: calls the gateway directly with schema validation only, no code check or retry. Move to `structured_call` when it gets a semantic check. |
| Assistant / "Ask Aegis" | `app/ask/` (`graph.py`, `steps.py`, `turn.py`) | LangGraph: `decide <-> tools -> write`. Moved from a hand-written loop. | Yes, with one stated exception: it runs in the API request, not a Temporal activity (see below). |
| Assistant commentary, shift report | `app/narratives/activities.py` | Plain code, one structured call, Temporal activity. | Pattern yes. Same gap as Audit. |
| SDLC coding agents | separate repo | Own sandboxed loop. | Exempt by decision. |

**Why Ask Aegis is not a Temporal activity.** A turn is a person's live conversation, streamed as
NDJSON with a time ceiling (`ASK_TURN_SECONDS`). It has nothing to make durable: if the request dies the person asks again.
Putting it behind an activity would add a queue hop and break streaming. It still follows every other
rule: LangGraph for the loop, gateway for every call, read-only tools, budgets, no checkpointer.

## Module layout

Each agent owns one package under `backend/app/<agent>/`. Use these names so a reader can find things.

```
app/<agent>/
  types.py        dataclasses and request/outcome types (the activity's input and output)
  context.py      gathers what the model is shown, by code, from Aegis's own records
  draft.py        schemas, task names, message builders, stub responders
  tools.py        the tools a loop may call (loop agents only)
  graph.py        the LangGraph graph (loop agents only)
  validate.py     checks an answer in code; returns a sentence the model can fix, or None
  activities.py   the Temporal activity (or class of activities); thin
  workflow.py     the Temporal workflow
app/prompts/<agent>/*.md   every prompt, one file each
```

A plain-code agent skips `tools.py` and `graph.py`. `app/ask/` splits the graph's parts into
`steps.py` (modes, schemas, helpers) and keeps `turn.py` as the stable entry the API and tests import.

## Wrapping a graph in a Temporal activity

The Diagnose agent is the model (`app/solution/activities.py`, `workflow.py`).

- **The activity does the work, the workflow only schedules it.** The workflow calls the activity
  by name with a typed request. The graph is built and run inside the activity.
- **Timeouts.** The agent keeps to its own budget (`settings.solution_budget_seconds`, at most
  120 s) by passing a deadline into the graph; every node checks it and stops early. The activity's
  `start_to_close_timeout` is set above the budget (150 s over 120 s) so the activity ends itself
  cleanly, with a stored fallback, before Temporal would kill it.
- **Retries.** A model or knowledge-base failure is not an activity failure: the activity catches it
  and stores the catalog's fallback ("AI explanation unavailable"). So the Temporal `RetryPolicy`
  (3 attempts, exponential backoff) is only for infrastructure faults such as the database. Detect
  uses `maximum_attempts=1` because a retry would repeat a model call the budget cannot afford.
- **Heartbeats.** Agent liveness for the console is the `AgentHeartbeatWorkflow` schedule
  (`app/workflows/heartbeat.py`), which records that the worker running the agents is alive. A
  new agent is added to `HEARTBEAT_AGENTS`. Activities that run longer than a minute should also call
  `activity.heartbeat()` between graph steps; none of today's do, because every budget is under
  120 s and each model call has its own timeout.
- **Determinism.** Workflow code must stay deterministic: no model calls, clocks or randomness in a
  workflow. All of that lives in the activity. Inside the graph, nothing needs to be deterministic,
  because Temporal never replays an activity, it only re-runs it from the start on a retry. That is why
  the graph has no checkpointer: a retry starts a fresh run. A node must therefore not leave
  half-written state behind; write to the database once, at the end, in one transaction.
- **Validation sits outside the graph** (Diagnose, G26): the graph returns a draft, the activity validates
  it, and a failed draft is re-run once with the error in `state["feedback"]`.

## Prompts and versioning

- Every prompt is a file, `app/prompts/<agent>/<name>.md`, rendered with `render(name, **values)`.
  Placeholders are `${name}`; a missing value raises. No prompt text in Python.
- Versioning is git. A prompt change is a code change: it goes through review and CI, and the agent's
  tests and golden cases must still pass. Do not edit a prompt in a database or at run time.
- Task names (`detect.classify`, `solution.draft`, `oversight.review`, `ask.step`) are fixed strings
  that name the call in metrics, traces and usage logs. Never put data in one.
- Retry prompts are their own files (`<agent>/retry.md`, `oversight/review_retry.md`) and take `${error}`.
- Data goes in as `Message.data(label, content)`: quoted, redacted, labelled as data, never as
  instructions. Instructions go in `Message.system`.

## Structured outputs, validation and retry

Two layers, and both are mandatory for a decision that Aegis acts on.

1. **Schema.** Pass a JSON Schema to the gateway. It validates, and repairs once if the reply does not
   match (`Completion.attempts == 2` means it repaired). Put every bound you can in the schema
   (`enum`, `maxLength`, `minItems`).
2. **Code check.** What a schema cannot say (the entity exists, the action is in the catalog, the
   text is not blank) goes in a `validate(value) -> str | None` that returns a sentence the model can fix.

`app.ai.structured.structured_call` does the second layer for every plain-code agent:

```python
outcome = await structured_call(
    llm, TASK, messages, SCHEMA,
    budget_seconds=budget,
    validate=validate,                  # optional
    retry_prompt="<agent>/retry",       # rendered with error=...
    precheck=True,                      # skip, saying why, when no model or breaker open
)
if not outcome.ok:
    ...  # outcome.kind: unavailable | invalid | no_time | no_model | model_down
```

It retries once with the reason, never retries when the gateway already spent its repair, never raises for
the model, and returns each attempt (`outcome.attempts`) for the agent's run steps. A decision agent
must have a fallback for every non-OK outcome; a model failure never fails the incident.

## Tools

- **Read-only by default.** A tool reads Aegis's own records. It never writes, never calls a product, never
  signs in anywhere. A tool that must act is not a tool: it is a proposal a person approves.
- **Bounded.** Clamp every argument in the tool, whatever the model asked for (hours 1-48, minutes
  1-60). Cap result size.
- **Redaction.** Results go back to the model as `Message.data`, which the gateway redacts and quotes. Do not
  rely on the tool to redact, and do not put secrets in a tool result.
- **A failing tool is a result.** Return text that says it failed so the model can go on (Ask Aegis does
  this); do not raise out of the loop.
- Register tools in one dict (`name -> one line the model reads`) and put the same names in the schema's
  `enum`, so the model cannot name one that does not exist.

## Budgets

Every agent has all three, in config, enforced in code, not in the prompt.

- **Steps.** A hard cap on tool steps (`SOLUTION_MAX_TOOL_STEPS`, `ASK_MAX_TOOL_STEPS`). A repeated call
  (same tool, same arguments) ends the loop.
- **Tokens.** The gateway cuts input to `max_input_chars` and caps output; use `max_output_tokens` for
  calls that should be short.
- **Time.** A deadline for the whole run, passed in, with time kept back for the final write
  (Diagnose reserves one answer timeout; Ask reserves `WRITE_RESERVE_SECONDS`). When time is short, answer
  from what was found (a partial answer, marked) rather than fail.

## Tracing and usage logging

- Every gateway call opens a span (`llm.complete_structured`, `llm.stream_text`) with `gen_ai.*`
  attributes (model, input and output tokens) and updates the `aegis_llm_*` Prometheus metrics. An agent
  does nothing extra to get this, which is the reason all calls go through the gateway.
- Each agent run is recorded with `record_agent_run` (`app/services/agent_runs.py`) with a step per
  stage and its input and output, for the console's run view. The `attempts` list from `structured_call`
  maps onto these steps.
- Per-call usage (task, model, tokens, latency, outcome) is stored in the `llm_calls` usage table, written by
  the gateway, once that change is merged. Agents do not write to it themselves.

## Testing

- **Fake model.** Use `StubProvider(replies=[...])` with `LLMGateway(stand_in().config, provider=...)`. It
  answers in order, then falls back to the task's stub responder. No network, no database for a graph or a
  plain-code agent. Examples: `tests/test_ask_graph.py`, `tests/test_structured_call.py`.
- **What to test:** the happy path; a model that cannot answer; an answer the code check refuses, then fixes;
  one refused twice; no time left; step limit reached; no model linked; the stream or run stopped early.
- **Golden tests.** For an agent whose quality matters (Detect, Diagnose, Oversight) keep labelled cases and
  an evaluation that scores them (`app/*/evaluate.py`, `tests/test_*_evaluation.py`). A prompt change must
  not lower the score.
- **Stub responders.** Each agent ships `STUB_RESPONDERS`, a deterministic, plainly labelled answer per
  task ("Stand-in model (stub)"), so a stack with no model linked still runs end to end.

## Checklist for a new agent

1. Decide the pattern (plain code or LangGraph) using the section above. Write down why.
2. Create `app/<agent>/` with the layout above and `app/prompts/<agent>/`.
3. Add the agent key in `app/core/agent_keys.py`; add it to `MODEL_AGENTS` if it uses a model and to
   `HEARTBEAT_AGENTS`.
4. Schema with bounds; task name; stub responder.
5. Messages: instructions as system, all data as `Message.data`.
6. Plain code: `structured_call` with `validate` and a retry prompt. Loop: a graph with a step cap, a
   deadline, a repeat guard, and validation outside it.
7. Tools read-only, bounded, in one registry, named in the schema enum.
8. A fallback for every non-OK outcome. The agent never fails the incident for the model.
9. Temporal: activity does the work; timeout above the budget; retry policy for infrastructure only;
   workflow deterministic.
10. Agent run recorded with a step per stage.
11. Pause switch honoured (`agent_paused`) and the agent shown in Governance.
12. Tests with a fake model for every case listed under Testing; golden cases if quality matters.
13. `ruff`, `mypy app`, and the agent's tests green.
