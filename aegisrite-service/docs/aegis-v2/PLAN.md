# Aegis v2: implementation plan

Branch `aegis-v2` in `aegisrite-service` and `aegisrite-web`, cut from `main` on 2026-10-29.
Target: the agreed seven-agent flow (`Aegis-Architecture-Flow.pdf`), except the code-fix route and the SDLC Service.

## Decisions (agreed 2026-10-29)

| Topic | Decision |
|---|---|
| Agents | Detect, Diagnose, Planning, Verify, Oversight, Audit, Assistant. Coding stays `planned`. Oversight and Audit split on 2026-10-29. |
| Names | Full rename (B1 and B1b): keys `detect`, `diagnose`, `planning`, `verify`, `oversight`, `audit`, `assistant`, with a migration. History stays readable. |
| Known faults | Always Diagnose first, then Planning (no shortcut). |
| Verify fails | First failure: back to Diagnose automatically. Second failure: wait for people. |
| Action path | A test action endpoint in a test kit (compose profile), not in RiteSync. |
| Oversight | Watches every decision: a model review of each decision as it happens, run asynchronously, never in the critical path. |
| Audit | Reviews on set intervals: the hourly hash-chain check (moved from today's Oversight agent) plus a scheduled review of a sample of closed incidents and decisions, with a report. |
| Code fix | Planning may answer "code change needed"; the incident waits for people with that note (`AWAITING_CODE_FIX`). No approval or SDLC hand-off yet. |
| Diagnose reads | Existing reads plus database sessions and slow queries through the map's read-only user. Traces, Kafka lag, config diffs later. |
| Rejections | A person rejecting an action plan types an instruction; Planning re-plans with it; the new plan goes through the gate again. |
| Publishing | Push `aegis-v2` only. No PRs, so CI does not run: every CI check is run locally instead. |

## Ground rules for every package

- Long-lived workflows: every change to `IncidentWorkflow`/`ActionWorkflow` behaviour goes behind `workflow.patched("<name>-v2")`.
  Temporal workflow type names stay stable (`@workflow.defn(name=...)`) so in-flight incidents replay.
- New states, outcomes, events: Alembic migration that widens the CHECK constraints, with a working downgrade.
- Model output is validated with JSON Schema through `LLMGateway.complete_structured`; data from the product is always quoted as data.
- The product boundary stays: only `executor/product_client.py` calls `/aegis/actions`; the backend never signs in to a product database
  (the signals service does, with the map's read-only user).
- Testing pace: each package runs only the tests for what it touches, plus `ruff` and `mypy` on changed files, and
  `alembic upgrade head` → `downgrade -1` → `upgrade head` when it adds a migration. The full suite (workflow tests on, in a Linux
  container: the Temporal test server does not start on Windows) runs once per phase, or at a handoff. It must be green to close a phase.
- The full set for closing a phase: `ruff`, `mypy` (strict), `pytest` with `TEST_DATABASE_URL`, workflow tests with `AEGIS_WORKFLOW_TESTS=1`,
  `opa test` at 100% coverage when policies change, contract checks, `alembic upgrade head` + `downgrade -1` + `upgrade head`.
  Web: `npm run typecheck && npm test && npm run build`.
- One commit per package (or a few), clear message, pushed at the end of each phase.

## Work packages

### Phase 1: foundations

**B1. Agent rename (service).**
- Migration: `agents.key` detection→detect, solution→diagnose, remediation→planning, ai→assistant; insert `verify`; keep `oversight`, `coding`.
  Re-key `agent_controls`, the per-agent allow-list, model links, feature flags `remediation.propose|execute` → `planning.propose|execute`.
  `action_decisions.agent_key` history: new rows use new keys; old rows mapped when read (one mapping table in code).
- Constants, `MODEL_AGENTS` (+ `verify`, `oversight`), `HEARTBEAT_AGENTS`, `PLANNED_AGENTS`, prompt directories
  (`prompts/detection`→`detect`, `solution`→`diagnose`, `remediation`→`planning`, `ask`+`narratives` under `assistant`), audit actors for new rows.
- Gate: input `agent` = `planning`; regenerate `policies/tests/matrix/cases.json`; bump `policies/aegis/meta.rego`; regenerate contracts.
- Python package names stay for now (`app.solution`, …) to keep merges from `main` cheap; a mechanical package rename is B9, last.
- Tests: existing suite updated; a migration test that a database with old keys upgrades and downgrades cleanly.

**B1b. Seventh agent: Audit (service + web).**
- Migration adds `audit`. The hourly hash-chain check moves from `oversight` to `audit` (schedule, activity, heartbeat, pause,
  audit actor for new rows; history mapped). Oversight's seed text becomes "watches every decision" (built in B7).
- Console: `audit` in `src/agents.ts` and the per-environment pause list (seven agents); tests updated.

**B2. Logging the agents' reasoning (service).**
- `agent_steps.rationale` (text, redacted, ≤ 2,000 chars) beside the digests; filled from each model answer's reasoning field.
- `agent_runs` written by every agent (Assistant and Oversight too), so the Agents page counts are real.
- API: `GET /agents/{key}/runs/{id}` returns steps with rationale. Tests for redaction and truncation.

**W1. Console rename (web).**
- Every hard-coded key (`remediation`, `solution`, `detection`, `ai`) moves to the new keys; `ENV_AGENTS` gets all six; Governance and pause
  tables target `planning`; display names and wording ("Suggested solution" → "Diagnosis"). Tests for the Agents and EnvSetup pages.

### Phase 2: Diagnose and Planning

**B3. Diagnose (service + signals).**
- Diagnose runs first on every incident, known fault or not; Planning waits for it (budget `diagnose_seconds`; on timeout Planning
  proceeds with what it has and says so).
- Scope (code, no model): affected boxes from the System Map's links (`integrations/boxes.py::affected_boxes`), related open incidents
  (same component or linked boxes within the grouping window), a suggested merge (shown to people, never applied automatically).
- New read-only tools for the investigate loop: `probe_status` (latest probe results per box), `db_activity` (latest sessions and top slow
  queries per database box). The signals service collects sessions and slow queries with the read-only user on each database probe
  (PostgreSQL, MySQL/MariaDB, SQL Server, Oracle where the grant allows; a clear note when it does not).
- Output adds `scope` to the solution record; prompts updated; `make eval-solution` (renamed `eval-diagnose`) still passes on Qwen.

**B4. Planning (service + policy).**
- One model call returns: an action plan from the allowed catalog actions (any action whose parameters can be filled, checked by
  `services/plans.py::check_parameters`), or `code_change_needed` with a description, or `no_plan` with a reason, plus a fit score and tier.
  Known faults: the rule's plan is the starting point and the call scores it (today's fit check), able to say it does not fit.
- Code change needed → state `AWAITING_CODE_FIX`, wait for people, timeline event and notification.
- Rejection with instruction: `POST /approvals/{id}:reject` takes an optional `instruction`; the incident workflow signals Planning with it;
  Planning re-plans with the instruction quoted as data; the new plan goes through the gate (and a person) again. Rounds are recorded;
  after 3 rounds Planning stops and waits for people.
- New eval `make eval-planning` (12 cases: known fault fits/does not fit, new anomaly with a valid plan, code change, no plan, instruction honoured).

**W2. Incident page (web).**
- Diagnosis panel (cause, scope, investigation, evidence); Planning panel (plan, fit, tier, "code change needed" note, re-plan rounds);
  reject dialog with an "Instruction for Planning" field; new states, outcomes and events in the closed unions and wording.

### Phase 3: Verify and the action path

**B5. Test action endpoint (test kit).**
- `testkit/action-endpoint/`: a small FastAPI service implementing the action contract (precondition, start, status) and verifying the
  EdDSA token against `/.well-known/jwks.json`. Compose profile `testkit`; registered as the `actions` box on the demo map.
- Its actions clear the faults `make demo-outage` injects in the local RiteSync stack (for example restart the stopped container),
  plus a "no effect" mode to make a fix fail on purpose. Test-only; never part of the release zip.

**B6. Verify (service).**
- After the product reports success, the incident goes `VERIFYING`. Verify (code) re-checks over a quiet window
  (`verify_window_seconds`, default 600; 60 in tests): the rule has not fired again for the entity, the box's probe answers,
  database figures are back within baseline.
- Verified → `RESOLVED`/`ran_verified`; then one model call drafts a fix record (cause, what worked, outcome), stored as `fix_records`
  `pending`. A person approves or rejects it; approval pushes it to the KB (`POST /products/{id}/knowledge/records`, `kind: fix`).
- Failed → first time: incident reopens, Diagnose runs again with the failed attempt as context, then Planning, the gate…;
  second time: `FAILED`, wait for people. Notifications for verify failed and fix record waiting.

**W3. Verify and fix records (web).**
- Verify panel on the incident (checks, window, result, retry count); Catalog → Knowledge → "Fix records" tab with approve/reject;
  Rail badge for pending fix records.

### Phase 4: Oversight and Audit

**B7. Oversight and Audit (service).**
- The `audit` key and the move of the hourly chain check are done in B1b.
- Oversight reviews every decision: a schedule every minute reads new decision blocks (detection
  decisions, gate decisions, approvals and rejections, plans, verify results), sends each to the model with its context, and stores
  `oversight_reviews` (verdict `ok` | `concern` | `serious`, a reason, the block it reviewed). Never in the incident's critical path;
  capped per hour (`oversight_reviews_per_hour`, default 120), paused with the agent's switch.
- `serious` raises a finding and a notification; people mark reviews agreed / disagreed.
- Audit reviews on intervals: hourly chain check (code); every `audit_review_cron` (default weekly, Monday 06:00) one model-backed
  review of a sample of closed incidents (plan sound? fit score against the outcome? Verify agreed?), Detect's dismissals, and
  Oversight's own verdicts (did it flag the right things?). Stored as `audit_reports` with findings; people read it on the Audit page.

**W4. Oversight and Audit pages (web).**
- `/oversight`: live reviews list with filters (verdict, agent, incident), agree/disagree; Rail entry and badge.
- Audit: ledger check status and the interval reports (findings, sample, trend) on the existing Audit page, as a second tab.

### Phase 5: assistant, notifications, clean-up

- **B8.** Assistant: rename only, plus `agent_runs`. Notifications: kinds `verify_failed`, `code_fix_needed`, `fix_record_pending`,
  `oversight_serious`. Runbook and README updated.
- **B9.** Mechanical package rename (`app.solution`→`app.diagnose`, `app.remediation`→`app.planning`, `app.detection`→`app.detect`) after
  merging the latest `main`, so it conflicts once.

## Testing and validation

1. **Unit and integration (every package):** the checks listed in the ground rules, run locally because CI runs only on PRs.
2. **Workflow tests (Temporal time-skipping):** known fault through Diagnose → Planning → gate → run → Verify → resolved; new anomaly plan;
   reject with instruction → re-plan → approve; code change needed; hold → release → gate again; verify fails once → retry → verified;
   verify fails twice → people; Planning stops after 3 rounds.
3. **Model evals on Qwen 3.6 (DGX, `192.168.15.198:4000`):** `eval-detection` (≥ 90% precision, no missed known fault),
   `eval-diagnose` (faithfulness judge), new `eval-planning`, an Oversight sanity set (10 decisions, 3 seeded as bad), an Audit report sanity run. Results recorded.
4. **End-to-end on the local stack** (Aegis + RiteSync local + test kit, Qwen on the DGX), each scenario with timings and screenshots:
   - E1 known fault (RiteSync table fault) → Diagnose → Planning → approval → action → Verify → resolved → fix record → approve → in KB.
   - E2 new anomaly → Planning proposes → person rejects with an instruction → re-plan follows it → approve → action.
   - E3 a fix that does not work (test endpoint "no effect") → Verify fails → retry through Diagnose → fails again → waits for people.
   - E4 a fault whose answer is a code change → `AWAITING_CODE_FIX` with the note.
   - E5 kill switch on → hold → release → gate checks again → runs.
   - E6 Oversight reviews appear for every decision in E1–E5; a seeded bad decision is flagged.
   - E6b Audit: the hourly chain check runs under the `audit` agent; a forced audit review produces a report covering E1–E5.
   - E7 Assistant: Ask Aegis, commentary and shift report still work; the Agents page shows seven agents with real run counts.
   - E8 Upgrade path: a database from `main` with open incidents upgrades to v2; old incidents still display.
5. **Report:** what was built, every check and scenario with its result and evidence, defects found and fixed, what is not covered.

## Order and checkpoints

Phase 1 → 2 → 3 → 4 → 5, then testing. Web packages run beside the service packages of the same phase. After each phase: all checks green,
push, a short status to the user. Coding is done by Sonnet agents, one package at a time per repo, reviewed before each push.
