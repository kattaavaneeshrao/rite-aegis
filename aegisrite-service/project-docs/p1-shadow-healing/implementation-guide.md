# Phase 1 · Shadow Healing: Implementation Guide

**Status:** Approved, 11 Oct 2026. The product owner signed off decisions D1–D5, D7 and D8 in section 3, and changed D5. Stories are tracked in `project-management/p1-shadow-healing/`.
**Phase:** P1 of the [delivery plan](../aegis-agent-delivery-plan.md). Sprints S4–S5, BRD release R2.
**Builds on:** Phase 0, on branch `aegis-foundation`.
**Sources:** Aegis BRD, TRD and Architecture Document (all 8 Oct 2026). "TRD §6.4" means section 6.4 of the TRD. The TRD has no requirement IDs, so it is cited by section.

---

## 1. What ships

**When F01 fires, the incident shows what Aegis would have done and why. Nothing executes.**

### Demo, in LOCAL_STACK at sprint review

1. An Operator injects F01 on table `STG_O2C_ORDERS`.
2. Within 60 seconds the incident appears with tier Auto, priority High and outcome "Would have run A01 Re-queue table".
3. The incident shows the decision:
   - **SHADOW** at check 4, because LOCAL_STACK is in Shadow;
   - what would have happened otherwise: **RUN** at check 10;
   - the policy version and the inputs the gate saw.
4. Injecting F01 again on the same table adds to the same incident: detections becomes 2 and a new timeline entry appears.
5. With the kill switch turned on (through the admin CLI, since the button comes in P2), a new incident shows "Held: kill switch is on". Turning the switch off re-evaluates the held incident.
6. With the OPA container stopped, a new incident is still raised and shows "Held: policy engine unavailable". After OPA restarts, the incident is re-evaluated.
7. The Operator closes the incident with a reason, or the quiet window passes. A resolution record appears, flagged "Needs categorising".
8. The Operator categorises it, for example as "Cleared on its own". The flag clears and the category shows on the incident.
9. The audit ledger verifies, and every decision has its own `ACTION_DECIDED` block.

### Done when

- **Gate matrix.** All generated decision-gate cases pass with 100% policy coverage, in CI (TRD §19).
- **Every decision audited.** Each `action_decisions` row has exactly one `ACTION_DECIDED` ledger block; an integration test checks this.
- **Unreadable kill switch means hold.** Shown by a unit test, a workflow test and the demo (TRD §18.4).
- **Detection to incident under 60 seconds** for 95% of detections, measured by the `aegis_detection_to_incident_seconds` histogram (NFR-07).
- **Demo.** The demo above runs end to end in LOCAL_STACK.

---

## 2. Scope

### Builds (from the delivery plan)

| # | Feature | Where |
|---|---|---|
| 1 | Incident workflow: lifecycle, grouping, timeline | §7 |
| 2 | Decision gate `aegis.execution.decide` with its full test matrix | §8 |
| 3 | Remediation agent in Shadow, with "would run" on the incident timeline | §9 |
| 4 | Agent registry and run history (API only; the Agents screen is P3) | §9 |
| 5 | A resolution record for every closed incident, which seeds fix history | §10 |

### Carried in from Phase 0

These come from the P0 deferrals in `project-management/decision-log.md` and the open items in the P0 verification report.

| Item | Source | In P1 as |
|---|---|---|
| Group repeats on the same entity within a window | BR-DET-03, deferred | §7.2 |
| Product and environment switcher | BR-APP-01–04, deferred | §12 |
| Sign-in auditing | BR-AUTH-08, deferred | §13.5 |
| Session timeouts | BR-AUTH-05, deferred | **Moves to P2** with Entra sign-in (decision D7, approved) |
| Traces, metrics, feature flags, runbook entries, OPA policy tests, redaction before storage | P0 definition of done, deferred | §13, §8.6 |
| Agent identities | Lined up for P1 | System identities in the registry now; Entra workload identities lined up for P2 (§17) |
| A01 in the action catalog | Lined up for P1 | §6 |
| List columns: tier, outcome, duration | BR-INC-01, open | §12 |
| Incident filters | BR-INC-02, open | §12 |
| Full incident story: timeline and per-incident audit trail | BR-INC-03, open | §7, §12 |
| Header with name, initials, role and sign-out | BR-AUTH-07, open | §12 |
| Database refuses edits and deletes of the ledger | BR-AUD-03, open | §13.4 |
| F01 detected from real signals | Open | Stays out; it needs the connector framework (BRD R1) |

### Not in Phase 1

| Not built | Comes in |
|---|---|
| Executor, signed action tokens, the second gate check before execution | P2 |
| Approvals, kill-switch button, agent pause | P2 |
| Entra sign-in (backend-for-frontend), Redis sessions, session timeouts, fresh sign-in | P2 |
| Agents screen, editing agent controls, OPA bundle service, default limits | P3 |
| Mode-change workflow, Teams | P4 |
| AI agent, oversight agent, Langfuse | P5 |
| Similar incidents, embeddings, fix-history search | P6 |
| Server-sent events and `domain.events`; the console keeps 10-second polling | P2 or later |
| HMAC ledger with key epochs, TRD database schemas, row-level security, partitioning | Before staging |
| Rules other than F01; F01 from real signals | When RiteSync supplies definitions; connectors |

---

## 3. Decisions in this guide

The BRD, TRD and Architecture document leave gaps that P1 has to close. Each decision below gives the source it rests on.

| # | Decision | Why | Sign-off |
|---|---|---|---|
| D1 | **Local stack grows from 3 to 6 containers:** frontend, backend, worker, database, opa, core. The Core web UI is optional (`make up PROFILE=tools`). | The incident workflow needs Core and a worker, and the gate needs OPA (TRD §4.1, §6.3). The API stays stateless. | **Approved 11 Oct.** The container count is to be optimised later |
| D2 | **Core stores its data in PostgreSQL**, as databases `temporal` and `temporal_visibility` in the existing database container locally. Staging and production use a separate cluster. | PostgreSQL only; the current dev server uses SQLite. TRD §4.2 wants a separate cluster in production. | **Approved 11 Oct** |
| D3 | **The decision gate reports what would have happened in Shadow.** A SHADOW result carries `would_be`, which is the outcome of checks 5–10. | TRD §6.4 stops at check 4 in Shadow, which would hide the difference between BRD §6.1's "would have run" and "would have requested approval". | **Approved 11 Oct.** Extends TRD §6.4 |
| D4 | **Shadow incidents close** when the rule has been quiet for the rule's grouping window, or when an Admin or Operator closes them with a reason. | The BRD gives the end state "Closed" (§6.7) but no closing rule, and no manual close. | **Approved 11 Oct** |
| D5 | **Every closed incident gets a resolution record. If nothing ran, the record is flagged "Needs categorising"**, and an Admin or Operator categorises it (§10): false positive, cleared on its own, fixed by hand, duplicate, or not actionable. Only verified records and "fixed by hand" records feed P6's fix knowledge. | The delivery plan says every closed incident; BR-COD-12 says resolved incidents; Architecture §4.5 says only verified outcomes become knowledge. Categorising turns the Shadow log into review evidence (BR-GOV-06) and gives R2's false-positive rate (BRD §9.1). | **Approved 11 Oct, with change:** flag and let people categorise |
| D6 | **The incident workflow is keyed by the grouping key.** Detections start or signal `incident:<product>:<env>:<rule>:<entity>`, and the workflow creates the incident. | TRD §6.9: deterministic ids, so a repeat signals the existing incident. Core handles grouping, ordering and duplicate starts. | No |
| D7 | **Session timeouts move to P2**, together with Entra sign-in. Sign-in auditing stays in P1. | Timeouts belong to the session layer, and P2 needs that layer anyway for fresh sign-in on approvals (BR-AUTH-06). | **Approved 11 Oct.** Changes a P0 deferral |
| D8 | **The six open P0 items** are resolved as in section 2: five built in P1, while F01 from real signals waits for connectors. | They were left open in the P0 verification report. | **Approved 11 Oct** |
| D9 | The gate follows TRD §6.4's check order exactly, including kill switch before Shadow. A Shadow incident during a kill switch is shown as Held. | Matches BRD §6.2 precedence. | No |
| D10 | Live state (kill switch, pauses, holds, counters) is passed in the gate input, read from the database by the caller. Only the policy logic lives in OPA. | The kill switch must apply within 2 seconds (TRD §18.2); bundles take up to 10 seconds. | No |
| D11 | The remediation agent's **proposal step** runs in Shadow and is recorded as an agent run. Its execution step arrives in P2. | The plan asks for "would run" on the timeline and run history; Architecture §4.3 triggers the agent only on RUN. | No |
| D12 | Safe Mode is not a gate input. It only controls sandbox injection, as in P0. | Neither the BRD nor the TRD gives it a role in decisions. | No |
| D13 | One database schema (`public`) for now. TRD schemas, row-level security and partitioning come before staging. | One deployable backend; splitting brings no benefit until services split. | No |
| D14 | Packs live in `backend/packs/<product>/` as YAML and are loaded as data. | TRD P3: no product, table or rule in core code. | No |
| D15 | The Agents screen stays in P3, as planned. P1 ships the agent registry and run-history API. | Keeps P1 to two sprints. | No |

---

## 4. Architecture for P1

### Containers

| Container | Image | Runs | Change |
|---|---|---|---|
| frontend | `aegis-frontend:local` | Console, served by nginx | Updated screens |
| backend | `aegis-backend:local` | API. On start: migrations, then pack sync, then uvicorn | Changed |
| worker | `aegis-backend:local` (same image) | Core worker: incident workflows, remediation-agent activities, heartbeat schedule; detections consumer when enabled | **New** |
| database | `pgvector/pgvector:0.8.0-pg16` | Aegis database, plus Core's two databases | Changed |
| opa | `openpolicyagent/opa:1.0.0-debug` | Decision gate | Leaves the `platform` profile |
| core | `temporalio/auto-setup:1.29.7`, the last auto-setup release | Core server on PostgreSQL | Replaces the SQLite dev server |
| core-ui | `temporalio/ui:2.54.1` | Core web UI | Optional: `tools` profile |
| ritesync-actions-mock | built from `mocks/ritesync-actions` | Mock RiteSync action endpoint (story S9) | Optional: `mocks` profile |
| redpanda, redpanda-console | unchanged | Event bus | Stay optional: `platform` profile |

`auto-setup` creates Core's databases and schema on first start. It is for LOCAL_STACK only; staging and production install Core with Helm on its own cluster (TRD §4.2). Pin an exact tag that still ships `auto-setup`. If none does by implementation time, use `temporalio/server` plus a one-shot `admin-tools` schema job instead.

### How the pieces connect

```mermaid
flowchart LR
    SIM["Console Simulate /<br/>F01 injector"] --> API["backend<br/>API"]
    RP[("Redpanda<br/>detections, optional")] -.-> CONS
    API -->|"signal-with-start"| CORE["core<br/>Core server"]
    subgraph W["worker"]
        CONS["Detections consumer"]
        WF["IncidentWorkflow<br/>queue ritesync.incidents"]
        REM["Remediation agent<br/>propose_action activity"]
    end
    CONS -->|"signal-with-start"| CORE
    CORE --> WF
    WF --> REM
    REM -->|"decide"| OPA["opa<br/>aegis.execution.decide"]
    WF & REM --> DB[("database<br/>Aegis + Core")]
    API --> DB
    UI["frontend<br/>console"] --> API

    classDef focal fill:#E5EDFB,stroke:#2F6FD0,stroke-width:2px
    class WF focal
```

### F01 in Shadow, step by step

```mermaid
sequenceDiagram
    autonumber
    participant S as Detection source
    participant I as Ingestion (API or consumer)
    participant C as Core
    participant W as IncidentWorkflow
    participant R as Remediation agent
    participant O as OPA gate
    participant DB as PostgreSQL and ledger

    S->>I: F01 on STG_O2C_ORDERS
    I->>I: Check registry, rule and Safe Mode, then redact
    I->>C: signal-with-start incident:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS
    C->>W: Start, or signal the running incident
    W->>DB: Incident, DETECTED event, audit block
    W->>R: Propose action (decision 1)
    R->>DB: Read rule, action, mode, kill switch, controls
    R->>O: decide(input)
    O-->>R: SHADOW, would_be RUN
    R->>DB: Decision, agent run, timeline entry, ACTION_DECIDED block
    W->>W: Wait for a repeat, a close request or the quiet window
    S->>I: F01 again, same table
    I->>C: signal-with-start, same id
    C->>W: Detection signal: grouped, quiet timer restarts
    W->>DB: Quiet window passed: close, resolution record, audit
```

### Backend layout

New modules follow P0's layering: router → service → repository → core.

```text
backend/
  app/
    worker.py                    # entry point: python -m app.worker
    core/core_client.py          # Core client from settings
    workflows/incident.py        # IncidentWorkflow, deterministic code only
    activities/incidents.py      # create, record repeat, close
    activities/remediation.py    # propose_action: build input, call gate, record
    schemas/gate.py              # gate input and output: the contract, as Pydantic models
    services/decision_gate.py    # OPA client, fail-closed
    services/gate_input.py       # builds the gate input from live state
    services/packs.py            # pack loader, run by: python -m app.cli sync-packs
    cli.py                       # admin commands: sync-packs, killswitch
    models/                      # rule, action, incident_event, decision,
                                 # agent, fix_history, feature_flag, killswitch
    api/v1/agents.py, catalog.py, killswitch.py
  packs/ritesync/                # pack.yaml, rules.yaml, actions.yaml
policies/                        # replaces docker/opa/policies
  aegis/execution/decide.rego    # the only folder the OPA server loads
  aegis/meta.rego                # policy version
  tests/execution/decide_test.rego
  tests/matrix/cases.json        # generated by tools/generate_matrix.py
  tools/generate_matrix.py       # independent oracle, see §8.6
contracts/decision-gate/         # decide-input.v1.json, decide-output.v1.json,
                                 # generated from app/schemas/gate.py
contracts/action-endpoint.v1.yaml  # P2 line-up, §17
mocks/ritesync-actions/            # P2 line-up, §17
```

---

## 5. Data model

All tables use UUID keys and UTC `timestamptz`. P1 adds one Alembic revision per story, starting at `0004`. Each revision must render offline in both directions, as in P0.

### Changes to `incidents`

| Column | Type | Notes |
|---|---|---|
| `severity` → **`priority`** | varchar(16) | Renamed. `CRITICAL`, `HIGH`, `MEDIUM`, `LOW`. Copied from the rule when raised (BRD §6.4) |
| `status` | varchar(32) | New values, below. P0's `DETECTED` rows are closed by the migration (`close_reason = migrated`) |
| `tier` | varchar(16) | `auto`, `approve`, `human`, `investigate`. The rule's tier when raised |
| `title` | varchar(255) | Rule name plus entity, e.g. "Extraction delay on STG_O2C_ORDERS" |
| `entity` | varchar(128) | The affected entity, e.g. the table |
| `grouping_key` | varchar(255) | `<product>:<environment>:<rule>:<entity>` |
| `outcome` | varchar(32) | `pending`, `would_run`, `would_request_approval`, `no_automatic_action`, `held`. P2 adds executed outcomes |
| `close_reason` | varchar(32), null | `fault_cleared`, `closed_by_user`, `migrated` |
| `first_seen_at`, `last_seen_at`, `closed_at` | timestamptz | Duration is `closed_at` (or now) minus `first_seen_at` |
| `detection_count` | int | Starts at 1 |
| `workflow_id` | varchar(255) | Core workflow id |

- **States in P1:** `OPEN` (raised, decision pending), `LOGGED_ONLY` (Shadow decision recorded), `HELD`, `CLOSED`.
- **Later states:** the check constraint lists the BRD §6.7 states now, so later phases don't change it: `AWAITING_APPROVAL`, `EXECUTING`, `HEALING`, `AWAITING_DBA`, `RESYNC_WINDOW`, `INVESTIGATING`, `FAILED`, `AWAITING_CODE_FIX`, `RESOLVED`.
- **Filter groups (BR-INC-02):** "Resolved/Closed" is `RESOLVED` and `CLOSED`. Everything else is "Open/Awaiting".
- **One open incident per key:** a partial unique index on `grouping_key WHERE status NOT IN ('RESOLVED','CLOSED')` keeps at most one open incident per key, even under races.

### New tables

**`rules`** (rule catalog, BR-GOV-07)

| Column | Type | Notes |
|---|---|---|
| `product_id` | uuid FK | Unique with `code` |
| `code` | varchar(16) | `F01` |
| `name`, `component`, `signature` | text | Signature is the plain description of what fires the rule |
| `default_tier` | varchar(16) | `auto`, `approve`, `human`, `investigate` |
| `default_priority` | varchar(16) | `CRITICAL`, `HIGH`, `MEDIUM`, `LOW` |
| `grouping_window_seconds` | int | BR-DET-03 |
| `action_code` | varchar(16), null | The mapped action |
| `enabled` | bool | |
| `pack_version` | varchar(32) | |

**`actions`** (action catalog, BR-APP-11, BR-GOV-10)

| Column | Type | Notes |
|---|---|---|
| `product_id`, `code` | uuid FK, varchar(16) | Unique together. `A01` |
| `name`, `description` | text | |
| `endpoint_path` | varchar(255) | `/aegis/actions/A01` (TRD §15.5) |
| `parameters_schema` | jsonb | JSON Schema for the parameters |
| `precondition`, `verification`, `rollback` | text | Plain descriptions until RiteSync supplies the real ones |
| `affected_systems` | text[] | |
| `enabled` | bool | |
| `pack_version` | varchar(32) | |

**`incident_events`** (the timeline; incident state is a projection of it, TRD P6)

| Column | Type | Notes |
|---|---|---|
| `incident_id`, `seq` | uuid FK, int | Unique together |
| `type` | varchar(32) | `DETECTED`, `DETECTION_GROUPED`, `DECISION_RECORDED`, `HELD`, `RELEASED`, `CLOSED`, `RESOLUTION_RECORDED`, `RESOLUTION_CATEGORISED` |
| `occurred_at` | timestamptz | |
| `actor`, `actor_type` | varchar | Same rules as the audit ledger |
| `source_event_id` | varchar(64), unique, null | A redelivered detection writes nothing |
| `data` | jsonb | Validated against a JSON Schema per type |

**`action_decisions`** (the shadow log reviewed before leaving Shadow, BR-GOV-06)

| Column | Type | Notes |
|---|---|---|
| `incident_id`, `decision_seq` | uuid FK, int | Unique together; the workflow supplies `decision_seq`, which makes the activity idempotent |
| `agent_key`, `action_code`, `entity` | varchar | |
| `phase` | varchar(16) | `proposal`. P2 adds `pre_execution` |
| `outcome`, `check_no`, `reason` | varchar, int, varchar | Gate output |
| `would_be_outcome`, `would_be_check`, `would_be_reason` | null unless SHADOW | Decision D3 |
| `policy_version` | varchar(32) | |
| `input` | jsonb | Full gate input |
| `input_digest` | char(64) | SHA-256 of the canonical input; also in the ledger |
| `evaluated_at`, `latency_ms` | timestamptz, int | |

**`agents`** (agent registry, BR-AGT-01, Architecture §4.3)

| Column | Notes |
|---|---|
| `key` | `remediation`, `ai`, `oversight`, `coding` |
| `name`, `identity` | `aegis-remediation`, `aegis-ai`, `aegis-oversight`; the coding agent's service principal |
| `kind` | `internal` or `external` |
| `autonomy_max` | `L0`–`L3` (Architecture §4.7) |
| `deployed` | Only `remediation` is true in P1 |
| `description`, `triggered_by`, `tools`, `guardrails` | From Architecture §4.3 |
| `last_heartbeat_at` | |

Status is computed, not stored:
- `running` when the heartbeat is under 2 minutes old;
- `degraded` when it is older;
- `not_deployed` when `deployed` is false.

`paused` arrives in P2.

**`agent_controls`**: `agent_id`, `product_id` (null), `environment_id` (null), `paused`, `forced_shadow`, `allow_list text[]`, `limits jsonb`, `updated_by`, `updated_at`. Unique per agent and scope. P1 seeds them and only reads them; editing comes in P3.

**`killswitch_state`**: a single row (`id = 1` by check constraint) with `on`, `reason`, `changed_by`, `changed_at`. Seeded off. P1 changes it only through the admin CLI, which writes an audit block; P2 adds the button.

**`agent_runs`** and **`agent_steps`** (run history, TRD §6.8)

- `agent_runs`: `agent_id`, `capability` (`propose_action`), `product`, `environment`, `incident_id`, `workflow_id`, `trigger`, `status`, `outcome`, `started_at`, `ended_at`, `trace_id`.
- `agent_steps`: `run_id`, `seq`, `step_type` (`build_input`, `policy_decision`, `record`), `input_digest`, `output_digest`, `latency_ms`, `policy_outcome`.

**`fix_history`** (resolution records, BR-COD-12)

| Column | Notes |
|---|---|
| `incident_id` | Unique |
| `product`, `environment`, `rule_code`, `entity`, `component`, `log_template` | `log_template` and `component` are null until later phases fill them |
| `root_cause` | Null in P1 |
| `resolution_type` | `none`, `action`, `code_fix`, `manual`. Becomes `manual` when categorised as fixed by hand |
| `action_code` | The action that ran or would have run |
| `outcome` | `closed_no_action` in P1 |
| `verified` | True only when Aegis ran and verified the fix (P2 onward); false in P1 |
| `shadow` | True if the decision was SHADOW |
| `close_reason` | |
| `review_status` | `needs_review` when nothing ran (decision D5); `categorised` once someone categorises it; `not_required` when verified |
| `category` | Null until categorised. `false_positive`, `self_cleared`, `fixed_manually`, `duplicate`, `not_actionable` |
| `category_note` | Free text. Required for `fixed_manually` (what was done) |
| `categorised_by`, `categorised_at` | |
| `knowledge_eligible` | Generated column: `verified OR category = 'fixed_manually'`. P6 indexes only these |
| `ticket`, `mr_url`, `files_changed`, `reviewer` | Null until P7 |
| `opened_at`, `closed_at`, `time_to_close_seconds` | |

**`feature_flags`**: `flag`, `product_id` (null), `environment_id` (null), `enabled`, `updated_by`, `updated_at`. The most specific match wins: environment, then product, then global.

---

## 6. Product pack: RiteSync rules and actions

- **Files:** `backend/packs/ritesync/pack.yaml` (key, version), `rules.yaml` and `actions.yaml`.
- **Loader:** `python -m app.cli sync-packs` validates the files against JSON Schemas and upserts by product and code. It records the pack version and writes a `PACK_SYNCED` audit block when anything changed.
- **When it runs:** on backend start, after migrations.

P1 seeds only what the phase needs: **F01 mapped to A01**. Neither the BRD nor the TRD defines F01 or A01, so the values below are provisional until RiteSync confirms them (§19).

| Field | F01 (provisional) | Basis |
|---|---|---|
| Name | Extraction delay / table lock | P0 scenario |
| Tier | `auto` | BRD R4 lists F01 as a low-risk Auto rule |
| Priority | `HIGH` | P0 scenario |
| Entity | Staging table | P0 diagnostic pack |
| Grouping window | 15 minutes | Proposed |
| Action | `A01` | BRD glossary: "RiteSync A01 Re-queue table" |

| Field | A01 (provisional) | Basis |
|---|---|---|
| Name | Re-queue table | BRD glossary |
| Endpoint | `POST /aegis/actions/A01` | TRD §15.5 |
| Parameters | `{ "table": string, "window": ISO 8601 interval, optional }` | TRD §15.5 example |
| Precondition, verification, rollback | "To be supplied by RiteSync" | BRD open question |

The other POC rules (F02, F04, F11, F16, F23, F36) are added as RiteSync defines them. F11, F16 and F02 are needed before P4. The gate matrix doesn't need them, because it uses generated inputs.

---

## 7. Incident lifecycle and `IncidentWorkflow`

### 7.1 Ingestion (API and consumer)

`POST /incidents/events` and the detections consumer share one service.

1. Validate the event. It gains a required `entity`; the injector and Simulate set it.
2. Look up the product, environment and rule. Unknown values give `UNKNOWN_ENVIRONMENT` or `UNKNOWN_RULE` (422 from the API, poison for the consumer).
3. Refuse injected events outside Safe Mode with `NOT_SAFE_MODE`, as in P0.
4. Redact the diagnostic pack (§13.3).
5. Signal-with-start the incident workflow:
   - id: `incident:<PRODUCT>:<ENV>:<RULE>:<entity>`
   - task queue: `<product>.incidents`, e.g. `ritesync.incidents`
   - signal: `detection`, carrying the event and the actor
   - id reuse policy: allow duplicates once closed
6. Return:
   - the API returns **202 Accepted** with `event_id` and `workflow_id`;
   - if Core is unreachable, the API returns **503 `CORE_UNAVAILABLE`**;
   - the consumer doesn't commit the offset, so the message is retried and nothing is lost (TRD §18.4).

### 7.2 States

```mermaid
stateDiagram-v2
    [*] --> OPEN: rule fires, new grouping key
    OPEN --> LOGGED_ONLY: gate says SHADOW
    OPEN --> HELD: gate says HOLD
    HELD --> OPEN: released or retry
    LOGGED_ONLY --> CLOSED: quiet for the window, or closed by a user
    HELD --> CLOSED: closed by a user
    CLOSED --> [*]
```

**Grouping (BR-DET-03).**
- Every detection with the same key, while the incident is open, joins that incident. It adds a `DETECTION_GROUPED` event, raises `detection_count`, updates `last_seen_at` and restarts the quiet timer.
- A duplicate event id is ignored, because `incident_events.source_event_id` is unique.

### 7.3 Workflow design

```text
IncidentWorkflow(key)
  wait for the first `detection` signal
  incident = create_incident(event)                # returns None if the event id was already seen: end
  if flag remediation.propose is on for product/env:
      evaluate()                                   # see below
  loop:
      wait for: detection | close_requested | release signals | quiet timer (rule window)
      detection        -> record_repeat(event), restart timer
      close_requested  -> close_incident(closed_by_user, actor, reason); break
      quiet timer      -> close_incident(fault_cleared); break
  if a detection arrived while closing: continue_as_new with it  # becomes a new incident
```

`evaluate()` runs `propose_action(incident_id, decision_seq)` (§9) and acts on its outcome:

| Outcome | Incident state | Workflow then |
|---|---|---|
| SHADOW | `LOGGED_ONLY` | Waits in the loop |
| HOLD `killswitch` | `HELD` | Waits for the `killswitch_released` signal, then evaluates again (BR-GOV-04). Turning the switch off signals every held incident; in P1 that is the admin CLI, in P2 the button |
| HOLD `agent_paused` / `security_hold` | `HELD` | Waits for `agent_resumed` or `hold_released`, then evaluates again. Nothing sends these until P2 (pause) and BRD R6 (holds) |
| HOLD `killswitch_unreadable` / `policy_unavailable` / `invalid_input` | `HELD` | Workflow timer retries at 1, 2, 5, then every 15 minutes |
| RUN / NEEDS_APPROVAL / NO_ACTION | `LOGGED_ONLY` | Recorded as "not executed: execution arrives in P2". This is reachable only if an environment leaves Shadow, which P1 has no way to do |

**Rules for the workflow code**
- Deterministic code only. All I/O goes through activities; time comes from `workflow.now()` (TRD §6.1).
- **Activity retries** (TRD §7.2): initial interval 1 s, backoff 2.0, maximum interval 5 minutes, at most 10 attempts. Validation errors are not retried. Start-to-close timeout 30 s.
- **Idempotent activities**:
  - `create_incident` uses the unique source event id;
  - `propose_action` uses the unique `(incident_id, decision_seq)`;
  - `close_incident` is a no-op when the incident is already closed.
- **Continue-as-new** when Core suggests it, for incidents that keep firing for days. Carry the incident id and state across.
- **Versioning:** incidents live for hours or days, so any change to workflow code after release uses `workflow.patched()`. Never edit a released code path in place.

---

## 8. Decision gate

### 8.1 Input

The input is defined by the Pydantic models in `backend/app/schemas/gate.py`, exported as `contracts/decision-gate/decide-input.v1.json`; a test fails if the export is stale. The caller builds the input from the database, and building it validates it.

```json
{
  "schema_version": 1,
  "now": "2026-10-20T09:14:03Z",
  "product": "RITESYNC",
  "environment": "LOCAL_STACK",
  "entity": "STG_O2C_ORDERS",
  "rule": "F01",
  "agent": "remediation",
  "tier": "auto",
  "env_mode": "shadow",
  "action": { "id": "A01", "enabled": true, "entity_count": 1 },
  "approval": { "present": false },
  "killswitch": { "on": false, "unreadable": false },
  "agent_pauses": [],
  "holds": [],
  "forced_shadow": [],
  "allow_list": ["A01"],
  "limits": { "per_hour": null, "per_action_entities": null, "windows": [], "freezes": [] },
  "counters": { "actions_last_hour": 0 }
}
```

- **Pauses and forced-shadow entries** have the form `{ "agent", "product"?, "environment"? }`. A missing product or environment means all.
- **Holds** have the form `{ "entity" }`. Security holds arrive in BRD R6, so P1 always sends an empty list.
- **`now`** is passed in so that time windows and freezes stay testable.
- **Kill switch:** if it can't be read, the caller sends `{"on": true, "unreadable": true}` (TRD §18.4).

### 8.2 Output

The output is defined the same way, exported as `contracts/decision-gate/decide-output.v1.json`.

```json
{
  "outcome": "SHADOW", "check": 4, "reason": "shadow",
  "would_be": { "outcome": "RUN", "check": 10, "reason": "all_checks_passed" },
  "policy_version": "2026.10.1"
}
```

### 8.3 Policy

The policy follows TRD §6.4's order: the first matching check decides. A sketch, in Rego v1:

```rego
package aegis.execution

import rego.v1

# Unknown or malformed input never runs anything (TRD P2).
default decide := {"outcome": "HOLD", "check": 0, "reason": "invalid_input"}

decide := object.union(gate, {"policy_version": data.aegis.meta.version}) if valid_input

gate := {"outcome": "HOLD", "check": 1, "reason": killswitch_reason} if {
	input.killswitch.on
} else := {"outcome": "HOLD", "check": 2, "reason": "agent_paused"} if {
	agent_paused
} else := {"outcome": "HOLD", "check": 3, "reason": "security_hold"} if {
	entity_held
} else := {"outcome": "SHADOW", "check": 4, "reason": "shadow", "would_be": tier_path} if {
	shadowed
} else := tier_path

# Checks 5-10. In Shadow the same result is reported as `would_be` (decision D3).
tier_path := {"outcome": "NEEDS_APPROVAL", "check": 5, "reason": "action_not_allowed"} if {
	not action_allowed
} else := {"outcome": "NEEDS_APPROVAL", "check": 6, "reason": "limit_or_window"} if {
	limit_reached
} else := {"outcome": "NEEDS_APPROVAL", "check": 7, "reason": "supervised_auto_tier"} if {
	input.env_mode == "supervised"
	input.tier == "auto"
} else := {"outcome": "NEEDS_APPROVAL", "check": 8, "reason": "approval_required"} if {
	input.tier == "approve"
	not input.approval.present
} else := {"outcome": "NO_ACTION", "check": 9, "reason": "manual_tier"} if {
	input.tier in {"human", "investigate"}
} else := {"outcome": "RUN", "check": 10, "reason": "all_checks_passed"}

killswitch_reason := "killswitch_unreadable" if {
	input.killswitch.unreadable
} else := "killswitch"
```

The sketch leaves six helpers to write:

| Helper | True when |
|---|---|
| `valid_input` | Every field in the input schema is present with the right type and enum |
| `agent_paused` | An entry in `agent_pauses` matches this agent and scope |
| `entity_held` | An entry in `holds` matches the entity |
| `shadowed` | `env_mode == "shadow"`, or a forced-shadow entry matches |
| `action_allowed` | The action is enabled and in `allow_list` |
| `limit_reached` | Any of: the hourly counter is at or over the limit; the entity count is over its limit; `now` is outside every window when windows are set; `now` is inside a freeze |

`data.aegis.meta.version` is set in `policies/aegis/meta.rego`. CI fails if a policy file changes without a version bump.

### 8.4 Client: fail closed

`services/decision_gate.py` posts to `{OPA_URL}/v1/data/aegis/execution/decide` with a timeout of `OPA_TIMEOUT_MS` and checks the result against the output schema. Any timeout, connection error, non-200 status, undefined result or schema mismatch returns:

```python
Decision(outcome="HOLD", check=0, reason="policy_unavailable", policy_version="unknown")
```

It also increments `aegis_gate_failures_total`.

### 8.5 When the gate is called

- **P1:** once, when the remediation agent proposes the action.
- **P2:** the executor adds the second call, just before execution (Architecture §3). Its `action_decisions` rows have phase `pre_execution`.

### 8.6 Test matrix

- **Dimensions:** tier (4) × mode (3) × kill switch (off, on, unreadable) × paused × held × forced shadow × action allowed × limit reached × approval present.
- **Size:** 4 × 3 × 3 × 2⁶ = **2,304 matrix cases**, plus 54 edge cases and 53 malformed inputs: **2,411 in all**, well beyond the TRD's "48+".
- **Oracle:** `policies/tools/generate_matrix.py` is a small Python implementation of TRD §6.4 plus decision D3. It writes `policies/tests/matrix/cases.json`, one case per line. **Someone other than the policy author writes it**, so the policy and its expected results aren't the same person's reading of the TRD.
- **Rego test:** `policies/tests/execution/decide_test.rego` evaluates every case, collects failures with `print` so `opa test -v` names them, and passes only if there are none. It also has hand-written tests for each check and helper.
- **CI:** runs `opa test policies -v --coverage` and fails below 100% coverage (TRD §19). Locally, run `make policy-test`, which uses the running `opa` container.

---

## 9. Remediation agent, registry and run history

### 9.1 `propose_action(incident_id, decision_seq)`

The activity runs on the worker as `system:aegis-remediation`.

1. **Read** the incident, rule, action, environment mode and agent controls for the scope. It also reads the kill switch; if that read fails, it sends `on: true, unreadable: true`.
2. **Build** the input and validate it against the input schema. If it is invalid, the decision is HOLD `invalid_input` and OPA is not called.
3. **Call** the gate (§8.4).
4. **Record**, in **one transaction**:
   - the `action_decisions` row;
   - an `agent_runs` row and its three `agent_steps` rows;
   - the incident projection (state, outcome) and a `DECISION_RECORDED` timeline entry;
   - an `ACTION_DECIDED` audit block, with the outcome as the reason and a payload of outcome, check, `would_be`, policy version, input digest and decision id.

**P1 guard.** The remediation agent has no HTTP client to products in P1, and no code path calls an action endpoint. A test checks this.

### 9.2 Registry

- **Seeds:** the four agents from Architecture §4.3, with only `remediation` deployed.
- **Heartbeat:** a Core schedule, `agent-heartbeat`, runs every 60 seconds on queue `aegis.system` and updates `last_heartbeat_at`. This follows TRD P5 (no cron, no in-process timers).
- **Startup:** the worker creates the schedule if it doesn't exist.
- **Decisions in the last 24 hours** (BR-AGT-01) are counted from `agent_runs`.

---

## 10. Resolution records

`close_incident` does all of the following in one transaction:
- sets `CLOSED`, `close_reason` and `closed_at`;
- appends the `CLOSED` and `RESOLUTION_RECORDED` events;
- writes the `fix_history` row (§5);
- writes the `INCIDENT_CLOSED` and `RESOLUTION_RECORDED` audit blocks.

In P1 every record has resolution type `none`, outcome `closed_no_action`, `verified = false` and **`review_status = needs_review`**. It keeps the would-have action, so reviewers can see what Aegis proposed.

### Categorising flagged records (decision D5)

An Admin or Operator categorises each flagged record from the incident page, or works through the "Needs categorising" filter on the incident list.

| Category | Meaning | Effect |
|---|---|---|
| False positive | The rule fired, but there was no fault | Counts toward the rule's false-positive rate |
| Cleared on its own | A real fault that went away without anyone acting | Kept for rule tuning |
| Fixed by hand | A person fixed it. A note saying what was done is required | Resolution type becomes `manual`; eligible for fix knowledge in P6 |
| Duplicate | Same fault as another incident | Kept for grouping tuning |
| Not actionable | A real fault that nobody can or should fix (for example, planned maintenance) | Kept for rule tuning |

- **Recording.** Categorising writes `category`, `category_note`, `categorised_by` and `categorised_at`. It also writes a `RESOLUTION_CATEGORISED` timeline entry and an audit block with the category as the reason.
- **Changing a category.** Allowed with a reason. The earlier category stays in the timeline and the ledger.
- **What it gives.** The categories are the evidence for the Shadow review before an environment leaves Shadow (BR-GOV-06). Their false-positive share per rule is the rate R2's gate asks to agree (BRD §9.1).
- **Fix knowledge.** Only records with `knowledge_eligible = true` (verified, or fixed by hand) feed P6. This keeps Architecture §4.5: nothing becomes knowledge without a verified outcome or a person vouching for it.

---

## 11. API changes

All paths are under `/api/v1`, and every route requires sign-in as in P0. Errors keep P0's envelope; the TRD's RFC 9457 errors are a later change.

| Method and path | Who | Change |
|---|---|---|
| `GET /incidents` | All roles | Filters: `product`, `environment`, `scope=environment\|all`, `state=open\|closed\|all`, `priority`, `tier`, `rule`, `review=needs_review`. Returns the new columns. Default sort: priority, then newest |
| `GET /incidents/{id}` | All roles | Adds tier, priority, state, outcome, duration, detections, first and last seen |
| `GET /incidents/{id}/timeline` | All roles | New: `incident_events` in order |
| `GET /incidents/{id}/decisions` | All roles | New: decisions with the gate input |
| `GET /incidents/{id}/audit` | All roles | New: ledger blocks whose target is this incident |
| `GET /incidents/{id}/resolution` | All roles | New: the `fix_history` row, or 404 while open |
| `POST /incidents/{id}/resolution:categorise` | Admin, Operator | New. Body: `category`, `note` (required for `fixed_manually`), `reason` (required when changing an existing category). 409 if the incident is still open |
| `POST /incidents/{id}:close` | Admin, Operator | New. Reason required. Signals the workflow. 409 `ALREADY_CLOSED` |
| `POST /incidents/events` | Admin, Operator | **Now 202 Accepted**. 503 `CORE_UNAVAILABLE` when Core is down |
| `GET /rules`, `GET /actions` | All roles | New: read-only catalog |
| `GET /agents`, `GET /agents/{key}`, `GET /agents/{key}/runs` | Admin, Operator | New: registry and run history for the P3 screen |
| `GET /killswitch` | All roles | New: state for the header |
| `POST /auth/logout` | All roles | New: writes the sign-out audit block |

---

## 12. Console changes

Add `react-router` for state kept in the address bar (BR-APP-04) and TanStack Query for polling and caching (TRD §17). Polling stays at 10 seconds.

### Header
- **Product and environment switcher**, kept in the address (`?product=RITESYNC&env=LOCAL_STACK`), in fixed environment order (BR-APP-01–04).
- **Kill-switch state**, read-only (BR-GOV-02).
- **Signed-in user:** name, initials, role and sign-out (BR-AUTH-07). In mock mode the name comes from the email address.
- **Simulate** shows only for Admins and Operators, and only when the selected environment is in Safe Mode (BR-SBX-06).

### Incident list
- **Columns (BR-INC-01):** id, title, environment, table, rule, tier, priority, state, outcome, duration, first seen.
- **Filters (BR-INC-02):** scope (this environment or all), state (All, Open/Awaiting, Resolved/Closed), priority and tier. Also "Needs categorising" (decision D5), with a count beside it.
- Status is always shown in words as well as colour (NFR-12).

### Incident detail
- **"What Aegis would have done"** in plain words, from the BRD §6.1 Shadow column:

  | Outcome | Wording |
  |---|---|
  | `would_run` | "Would have run A01 Re-queue table" |
  | `would_request_approval` | "Would have requested approval for …" |
  | `no_automatic_action` | "No automatic action: Human tier" (or Investigate tier) |
  | `held` | "Held: kill switch is on", or "Held: policy engine unavailable" |

  Below the wording come the check that decided, the would-be result, the policy version and the inputs (collapsed by default).
- **Timeline:** every `incident_events` entry, in UTC with local time on hover.
- **Evidence:** as in P0.
- **Audit entries** for this incident.
- **Resolution record**, once the incident is closed. While flagged "Needs categorising", Admins and Operators see a category picker with a note field. The note is required for "Fixed by hand"; changing a category needs a reason.
- **Close** button with a required reason, for Admins and Operators.

---

## 13. Cross-cutting work

### 13.1 Feature flags
- **Flag `remediation.propose`:** on for LOCAL_STACK, off for STALLION_PROD and SUMMIT_PROD until the staging review.
- **Changes in P1** are made by migration. The UI comes in P3.
- **Every new P1 behaviour** checks a flag per product and environment (definition of done).

### 13.2 Observability (TRD §18.1)
- **Traces:** OpenTelemetry SDK, instrumenting FastAPI, SQLAlchemy, httpx (OPA calls) and Core (`temporalio.contrib.opentelemetry`).
  - Export over OTLP when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
  - An empty value turns export off, so no collector is needed locally.
- **Metrics:** Prometheus, on `/metrics` for the API and on `WORKER_METRICS_PORT` for the worker.

  | Metric | Labels |
  |---|---|
  | `aegis_detections_received_total` | `product`, `environment`, `rule`, `result=new\|grouped\|duplicate` |
  | `aegis_detection_to_incident_seconds` (histogram, NFR-07) | |
  | `aegis_incidents_raised_total` | |
  | `aegis_incidents_closed_total` | `close_reason` |
  | `aegis_gate_decisions_total` | `outcome`, `check` |
  | `aegis_gate_failures_total` | `reason` |
  | `aegis_gate_latency_seconds` | |
  | `aegis_resolutions_categorised_total` | `product`, `rule`, `category` |

  Core's own SDK metrics are not exported yet; adding them needs a second port on the worker.
- **Logs:** add `trace_id` and `incident_id` to every JSON log line.

### 13.3 Redaction before storage
- Run the diagnostic pack and evidence lines through redaction at ingestion, before anything is stored.
- Extend `redact_sensitive_data` with value patterns: `password=`, connection strings and bearer tokens. Add a test for each pattern.

### 13.4 Audit
- **Events added in P1:**
  - `ACTION_DECIDED`, `INCIDENT_HELD`, `INCIDENT_RELEASED`, `INCIDENT_CLOSED`, `RESOLUTION_RECORDED`, `RESOLUTION_CATEGORISED`;
  - `PACK_SYNCED`, `KILLSWITCH_CHANGED` (CLI);
  - `AUTH_SIGN_IN`, `AUTH_SIGN_OUT`, `AUTH_ACCESS_DENIED`.

  P0's `INCIDENT_DETECTED` stays as it is.
- **Repeat detections** go on the incident timeline, not the ledger. They change no state and would flood the ledger.
- **Immutability (BR-AUD-03, TRD §16.6):** a migration adds a trigger that rejects `UPDATE`, `DELETE` and `TRUNCATE` on `audit_blocks` for every role.
  - The test fixture's `TRUNCATE` (in `conftest.py`) must run with `SET LOCAL session_replication_role = replica`, in the test database only.
  - The database owner can still disable the trigger. Separate least-privilege database roles (TRD §14.4) are required before staging.

### 13.5 Sign-in
- Issuing a mock token writes `AUTH_SIGN_IN`.
- Every 401 or 403 writes `AUTH_ACCESS_DENIED`, with the path as target (BR-AUTH-08).
- Sign-out writes `AUTH_SIGN_OUT`.
- Entra sign-in and session timeouts come in P2 (decision D7).

### 13.6 Runbook
Add `project-docs/p1-shadow-healing/runbook.md` with entries for:
- worker down;
- Core down;
- OPA down (everything held);
- kill switch unreadable;
- an incident stuck `HELD`;
- a pack sync failure.

---

## 14. Configuration and local stack

New `.env` settings. Each is added to `.env.example` and to `Settings`, with no defaults in code. An empty value is allowed only where it means "off".

```dotenv
# --- Core (Temporal) on the Aegis PostgreSQL ---
CORE_NAMESPACE=default
CORE_DB=temporal
CORE_VISIBILITY_DB=temporal_visibility

# --- Decision gate ---
OPA_TIMEOUT_MS=2000

# --- Worker ---
WORKER_METRICS_PORT=9464
HEARTBEAT_INTERVAL_SECONDS=60

# --- Observability (empty endpoint = tracing export off) ---
OTEL_SERVICE_NAME=aegis
OTEL_EXPORTER_OTLP_ENDPOINT=
```

**Makefile**
- `make up` waits for all six containers.
- New `make policy-test` runs `opa test /policies -v --coverage` inside the `opa` container.
- New `make killswitch ON=true REASON="…"` runs the admin CLI in the backend container.

**Compose**
- `opa` and `core` move to the default profile.
- `worker` is added, depending on `database`, `core` and `opa` being healthy.
- `backend` depends on `core`.
- OPA mounts `../policies` instead of `./opa/policies`.

---

## 15. Testing and CI

| Level | Covers | Tool | Gate |
|---|---|---|---|
| Policy | 2,304 matrix cases, malformed inputs, each check and helper | `opa test`, generated cases | 100% pass, 100% coverage |
| Unit | Input builder, kill switch unreadable, client fail-closed (timeout, 500, bad output), redaction patterns, pack loader, outcome wording | pytest | 85% line coverage on new packages (TRD §19) |
| Workflow | New incident; grouped repeat; duplicate event id; quiet-window close; user close; kill-switch hold then release; policy unavailable then retry; detection arriving during close; continue-as-new; flag off | Core's time-skipping test environment (`temporalio.testing`) | Every path in §7.3 |
| Integration | Migrations up and down; one open incident per key under concurrent starts; audit trigger refuses edits; decision and audit block written together; P0 suite still green | pytest with `TEST_DATABASE_URL` | Every pull request |
| End to end | The demo in §1 | Manual in P1; Playwright from P2 | Sprint review |

**CI:** add a GitHub Actions workflow running lint, type checks, unit tests and `opa test --coverage` on every pull request. Database and workflow tests run in CI against service containers. Developers' machines don't need them.

---

## 16. Stories and sprint plan

Each story is one pull request or a small series, and each ends with its slice demoable in LOCAL_STACK.

### Stories

**S1 · Core and OPA in the local stack**
- **Build:**
  - Core on PostgreSQL (`auto-setup`, pinned);
  - the worker entry point and container;
  - OPA leaves the `platform` profile and policies move to `policies/`;
  - the `.env` settings, Makefile targets and Docker README;
  - the OpenTelemetry and Prometheus scaffolding;
  - the `feature_flags` table and reader.
- **Accept when:**
  - `make up` brings up six healthy containers;
  - the worker registers on `ritesync.incidents`;
  - `make policy-test` runs;
  - `/metrics` responds;
  - no SQLite anywhere.
- **Depends on:** nothing. Start in week 1 as the Core and OPA spike, the TRD §21.2 risk.

**S2 · RiteSync pack**
- **Build:** the `rules` and `actions` tables, the pack files and their schemas, the loader with its `PACK_SYNCED` block, and read-only `GET /rules` and `GET /actions`.
- **Accept when:** F01 → A01 loads on start; reloading an unchanged pack writes no audit block; an invalid file stops start-up with a clear error.
- **Depends on:** S1.

**S3 · Decision gate**
- **Build:** the input and output schemas, the policy, the oracle and generated matrix, the Rego tests, the fail-closed client, and the policy-version check in CI.
- **Accept when:** all matrix and malformed cases pass at 100% coverage; the client returns HOLD on timeout, error and bad output.
- **Depends on:** S1. Can run in parallel with S2.

**S4 · Incident lifecycle**
- **Build:**
  - the `incidents` changes and `incident_events`, and the migration that closes P0 incidents;
  - the ingestion change (`entity`, `UNKNOWN_RULE`, 202 response);
  - `IncidentWorkflow`: create, group, close, continue-as-new;
  - the close endpoint, and the timeline and audit endpoints;
  - updates to the P0 tests, the injector and Simulate.
- **Accept when:**
  - the §7 workflow paths pass;
  - two F01s on one table make one incident;
  - a redelivered event changes nothing;
  - with Core down the API returns 503 and the consumer retries without losing messages.
- **Depends on:** S1, S2.

**S5 · Remediation agent in Shadow**
- **Build:**
  - the `action_decisions`, `agents`, `agent_controls`, `killswitch_state`, `agent_runs` and `agent_steps` tables;
  - `propose_action`;
  - the hold and retry handling in the workflow;
  - the heartbeat schedule;
  - the registry and runs endpoints, and the decisions endpoint;
  - the kill-switch CLI.
- **Accept when:**
  - an F01 incident shows SHADOW with would-be RUN;
  - each decision has one `ACTION_DECIDED` block;
  - an unreadable kill switch, a stopped OPA and a malformed input each give HOLD and a later re-evaluation;
  - the remediation agent shows as running with a fresh heartbeat.
- **Depends on:** S3, S4.

**S6 · Resolution records and categorising**
- **Build:**
  - the `fix_history` table, with the review fields and generated `knowledge_eligible`;
  - the record write in `close_incident`;
  - the resolution and categorise endpoints;
  - the `RESOLUTION_CATEGORISED` timeline entry and audit block;
  - the `review=needs_review` list filter.
- **Accept when:**
  - every closed incident, whether closed by quiet window, user or migration, has exactly one record with the fields in §5;
  - S6's migration backfills records for the P0 incidents that S4's migration closed;
  - records where nothing ran start as `needs_review`;
  - categorising clears the flag and is audited, and changing a category needs a reason;
  - "Fixed by hand" refuses an empty note and sets resolution type `manual`;
  - `knowledge_eligible` is true only for verified and fixed-by-hand records.
- **Depends on:** S4. Finishes after S5, because it records the would-have action.

**S7 · Console**
- **Build:** the header (switcher, kill-switch state, user, sign-out), the list columns and filters with "Needs categorising", and the incident detail (would-have panel, timeline, audit, resolution with category picker, close).
- **Accept when:**
  - the demo in §1 can be run from the console, including categorising;
  - the selection survives a reload because it is in the address;
  - Code Owners see no Simulate and no Close;
  - all times show in UTC.
- **Depends on:** the S4 and S5 endpoints. Start against mocked responses in week 1 of S4.

**S8 · Hardening carry-ins**
- **Build:** the audit immutability trigger (with the fixture change), sign-in audit events, redaction before storage, the runbook, and a CI workflow if the repo has none.
- **Accept when:**
  - `UPDATE`, `DELETE` and `TRUNCATE` on `audit_blocks` fail;
  - secrets in a diagnostic pack are stored redacted;
  - sign-in, sign-out and access denied appear in the ledger.
- **Depends on:** S1.

**S9 · Line up P2: the action-endpoint contract and mock**
- **Build:**
  - `contracts/action-endpoint.v1.yaml`, from TRD §15.5;
  - a mock RiteSync action server in `mocks/ritesync-actions/`, behind a `mocks` profile, that accepts A01 and checks the token shape;
  - a short guide for the RiteSync team.
- **Accept when:** the contract is published to RiteSync by the end of S4.
- **Depends on:** nothing.

### Sprint plan, for 4 to 5 engineers

| Track | S4, weeks 1–2 | S5, weeks 3–4 |
|---|---|---|
| Platform | S1 (spike in week 1), S8 | S8 finish, observability dashboards, demo environment |
| Policy | S3 | S3 polish; help with S5 gate integration |
| Workflow | S2, then S4 | S5, S6 |
| Console | S7 against mocks | S7 against the real API |
| Integration | S9 (contract by end of S4) | Demo script, runbook, P2 line-up follow-up |

**If the sprints run tight**, cut in this order:
1. Observability dashboards (keep the metrics themselves).
2. The product switcher, if RiteSync is still the only product. Keep the environment switcher.
3. Continue-as-new (keep a test proving the history limit isn't reached in a 7-day firing run).

---

## 17. Lines up for P2

These have to be in place by the end of P1 so that P2 can start.

| Item | Who | Needed by |
|---|---|---|
| Action-endpoint contract and mock published (story S9) | Aegis team | End of S4 |
| A01 implemented against the contract in RiteSync's Backend API (port 9098), plus a definition of A04, which neither the BRD nor the TRD describes | RiteSync team | End of P1 |
| Ed25519 signing key in the secrets vault and a published key set. Includes the vault choice (HashiCorp or OCI), an open TRD decision | Platform and Security | End of P1 |
| Entra app registration for the console, and workload identities `aegis-remediation`, `aegis-ai`, `aegis-oversight` (carried over from P0's list) | Identity team | End of P1 |
| Redis for sessions (TRD §12.1), or a decision to keep sessions in PostgreSQL | Platform team | End of P1 |
| Approval rights per environment, and approval expiry: the BRD says both "expire after 4 h" (BR-APR-06) and "escalate after 4 h, expire after 24 h" (§6.5) | Product owner and Admins | End of P1 |

---

## 18. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| The team is new to Core (Temporal) and OPA (TRD §21.2) | Slow start | Story S1 doubles as a week-1 spike; pair on the first workflow and the first policy |
| F01 and A01 are undefined in the BRD and TRD | Wrong grouping or wrong proposal | Provisional values (§6), confirmed by RiteSync by the middle of S4 |
| F01 may fire only once per fault (on a change), not repeatedly while the fault lasts | Quiet-window close ends incidents while the fault persists | Ask RiteSync (§19); if so, close on a "cleared" signal instead |
| Long-running workflows meet code changes | Non-determinism errors in production | `workflow.patched()` from day one; a replay test of saved histories in CI |
| `auto-setup` image retired upstream | Local Core won't start | Fall back to `temporalio/server` with an `admin-tools` schema job (§4) |
| Three more containers | More memory on laptops (about 1 GB) | Resource limits as in P0; Core UI optional. The container count is to be optimised later (decision D1) |
| Gate matrix written by the policy author | Shared misreading passes the tests | The oracle is written independently (§8.6) |

---

## 19. Needs input

| Question | Who | Needed by |
|---|---|---|
| The F01 definition: signals, threshold, entity, grouping window, and whether it fires repeatedly while the fault lasts | RiteSync team | Middle of S4 |
| A01's parameters, precondition, verification and rollback | RiteSync team | Middle of S4 |
| Whether Shadow incidents should count toward "would have resolved" on the dashboard (BR-DASH-08 open question). The categories from decision D5 can feed this | Product owner | Before P4's dashboard work; not blocking P1 |

---

## Appendix: traceability

| Requirement | Story |
|---|---|
| BR-DET-02 (deterministic detection), BR-DET-03 (grouping), BR-DET-06 (detection continues while held) | S4 |
| BRD §6.1–6.2 (mode × tier, overrides); TRD §6.4 (policy); NFR-04 (fail-safe); NFR-19 (mode × tier tests) | S3, S5 |
| BRD §6.7 (lifecycle); TRD §6.3 (`IncidentWorkflow`), §6.9 (deterministic ids), §7.2 (retries) | S4 |
| BR-AGT-01–02 (registry, decisions), BR-AUTH-09 (system identities); TRD §6.8 (`agent_run`, `agent_step`) | S5 |
| BR-COD-12 (fix-history record), BR-GOV-06 (Shadow log reviewed), BRD §9.1 R2 gate (false-positive rate) | S6 |
| BR-INC-01–03, BR-APP-01–04, BR-AUTH-07, BR-GOV-02, BR-SBX-06, NFR-12, NFR-16 | S7 |
| BR-AUD-01–03, BR-AUTH-08, NFR-10, NFR-11; TRD §16.6 | S5, S8 |
| BR-APP-11, BR-GOV-07, BR-GOV-10 (catalogs) | S2 |
| TRD §15.5 (action-endpoint contract), §21.2 (contract and mock first) | S9 |
