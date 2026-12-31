# Aegis Service: Codebase Guide

**Branch:** `aegis-foundation` · **As of:** 12 Oct 2026 (Phase 2 built) · **Audience:** anyone joining the codebase.

> The console described here (`frontend/`) was removed on 29 Dec 2026. The console is now
> [aegisrite-web](https://github.com/RiteProductsPlatform/aegisrite-web).

This guide explains what has been built, what every folder and file is for, and how the pieces act on each other.
- **Section 1** says what exists.
- **Section 2** gives the picture.
- **Section 3** follows the flows end to end, naming the files at each step.
- **Section 4** is the file-by-file reference.
- **Sections 5–7** cover the data model, where to make common changes, and known gaps.

The *why* behind the design lives elsewhere:
- [delivery plan](../aegis-agent-delivery-plan.md): the 12 phases;
- [Phase 1 implementation guide](../p1-shadow-healing/implementation-guide.md): the design and its decisions D1–D15;
- [Phase 2 implementation guide](../p2-approve-and-run/implementation-guide.md): approve and run, decisions E1–E13;
- [decision log](../../project-management/decision-log.md): every approved decision.

---

## 1. What has been built

Aegis is Rite's operations and self-healing console. It detects faults in Rite products (RiteSync first), raises incidents and, phase by phase, learns to fix them safely. Three phases are built.

### Phase 0: Foundation slice

- **Incidents.** An F01 fault (RiteSync extraction delay / table lock) injected in LOCAL_STACK becomes an incident.
- **Audit ledger.** A hash-chained ledger records every change with who did it, what it was about and why; tampering is detectable.
- **Product registry.** RiteSync with three environments in a fixed order, all in Shadow. LOCAL_STACK is the only Safe Mode (test) environment.
- **Sign-in.** Mock sign-in with roles Admin, Operator and CodeOwner. Every API route requires sign-in.
- **PostgreSQL only.** Every setting comes from one `.env` file, and the app runs in Docker.

### Phase 1: Shadow healing

- **What Aegis would have done.** When F01 fires, the incident shows what Aegis would have done, and why. **Nothing executes.**
- **Incident workflow.** Each incident runs as a workflow on **Core** (Temporal). Repeats on the same table join the open incident. The incident closes when the rule goes quiet, or when an Admin or Operator closes it with a reason.
- **Decision gate.** A policy in **OPA**, `aegis.execution.decide`, decides every proposed action through 10 ordered checks. Unknown or broken state always means HOLD.
- **Remediation agent.** It proposes the rule's action, asks the gate and records the decision. It is audited, with run history.
- **Resolution records.** Every closed incident gets one. If nothing ran, the record is flagged "Needs categorising" for people to sort into one of five categories.
- **Console.** It has a product and environment switcher, the kill-switch state, the user, filters, and the full incident story.
- **Hardening.**
  - the database refuses edits and deletes on the ledger;
  - sign-ins and access denials are audited;
  - secrets are redacted from diagnostic packs before they are stored;
  - there are traces, metrics, feature flags, a runbook and CI.
- **Ready for Phase 2:** the product action-endpoint contract and a mock RiteSync action server.

### Phase 2: Approve and run

- **An operator approves; Aegis runs it.** In a Supervised environment every action waits for a person. Once approved, Aegis:
  - checks the gate again with live state;
  - re-checks the precondition;
  - signs a single-use token and calls the product;
  - follows the action until the product says it worked.

  A verified action resolves the incident; its resolution record is fix knowledge.
- **Approvals.** A reason is required, the first decision wins, and whoever raised the incident can't approve it. Unanswered approvals escalate at 4 hours and expire at 24.
- **Stopping.** The kill switch is in the console's header on every screen, and the remediation agent can be paused by scope. Nothing is called after either is turned on.
- **Sign-in.** Server-side sessions kept in Redis, which deletes ended sessions by itself, with Entra (built to the standard; tried against Entra once registered) or mock sign-in locally. Idle and absolute timeouts apply, and sensitive steps need a recent sign-in. Redis is the seventh container.
- **LOCAL_STACK can leave Shadow.** `make set-mode` moves it to Supervised. Only Safe Mode environments can be moved.

### Verified, and not yet verified

| Verified | Not yet |
|---|---|
| 34 policy tests, including 2,419 independently generated cases, at 100% coverage | 73 PostgreSQL tests (need a test database; CI runs them on every push) |
| 128 backend tests without a database (sessions on an in-memory Redis), plus 16 workflow tests on Core's test server | The `make up PROFILE=mocks` demo end to end |
| Lint and strict types; migrations render both ways; contract valid; 14 mock tests; console builds | Entra sign-in against Entra itself (waiting for the app registration) |

---

## 2. The system at a glance

```mermaid
flowchart LR
    subgraph browser["Browser"]
        UI["Console<br/>React + Vite"]
    end
    subgraph docker["make up: seven containers"]
        FE["frontend<br/>nginx"]
        API["backend<br/>FastAPI API"]
        WK["worker<br/>workflows, remediation agent, executor"]
        CORE["core<br/>Temporal server"]
        OPA["opa<br/>decision gate"]
        DB[("database<br/>PostgreSQL 16 + pgvector")]
        RD[("redis<br/>sign-in sessions")]
    end
    RP[("kafka")]
    MOCK["ritesync-actions-mock<br/>optional, PROFILE=mocks"]
    ENTRA["Microsoft Entra ID<br/>when AUTH_PROVIDER=entra"]

    UI --> FE
    FE -->|"/api"| API
    API -->|"read and write"| DB
    API -->|"sessions"| RD
    API -->|"start or signal workflows"| CORE
    API -.->|"sign-in"| ENTRA
    CORE -->|"tasks on ritesync.incidents and ritesync.actions"| WK
    WK -->|"activities write"| DB
    WK -->|"decide"| OPA
    WK -->|"signed action calls"| MOCK
    MOCK -.->|"fetches public keys"| API
    CORE -->|"its own 2 databases"| DB
    RP -.->|"detections"| WK

    classDef focal fill:#E5EDFB,stroke:#2F6FD0,stroke-width:2px
    classDef external stroke-dasharray: 5 5
    class WK focal
    class ENTRA,MOCK,RP external
```

Four ideas explain most of the code:

1. **Shadow mode.** Every environment starts in Shadow (BR-APP-13). Aegis decides and records, but never acts. From Phase 2, a Supervised environment runs actions a person approved; only Safe Mode LOCAL_STACK can be moved there so far.
2. **One decision gate.** Only `aegis.execution.decide` can turn a detection into a change. It is asked when an action is proposed and again just before the call, and anything unknown holds. Only the executor (`app/executor/`) ever calls a product.
3. **One workflow per incident.** Core is the incident's only coordinator. The workflow does no I/O itself; it calls **activities**, which do.
4. **Everything is recorded twice.**
   - The incident's **timeline** (`incident_events`) tells its story.
   - The **audit ledger** (`audit_blocks`) proves who did what. It is hash-chained and append-only.

---

## 3. How the files work together

### 3.1 Start-up: what `make up` sets off

```mermaid
sequenceDiagram
    autonumber
    participant M as Makefile
    participant C as docker/docker-compose.yml
    participant DB as database
    participant CO as core
    participant O as opa
    participant B as backend
    participant W as worker
    participant F as frontend

    M->>C: docker compose --env-file .env up --build --wait
    C->>DB: start PostgreSQL (POSTGRES_* from .env)
    C->>CO: start once database is healthy, then create the temporal and temporal_visibility DBs
    C->>O: start and load policies/aegis
    C->>B: start once DB, Core and OPA are healthy
    B->>B: alembic upgrade head (backend/alembic/versions/0001-0009)
    B->>B: python -m app.cli sync-packs (backend/packs/ritesync/*.yaml)
    B->>B: uvicorn app.main:app
    C->>W: start once backend is healthy: python -m app.worker
    W->>CO: poll ritesync.incidents and aegis.system, create the agent-heartbeat schedule
    C->>F: start once backend is healthy (nginx serves the built console)
    M->>B: alembic current: print the schema version
```

**Files involved, in order:**

| Step | File | Role |
|---|---|---|
| 1 | `Makefile` | `make up` runs Compose with `.env` and waits for health |
| 2 | `.env` (from `.env.example`) | Every setting; Compose refuses to start if one is missing |
| 3 | `docker/docker-compose.yml` | Defines the seven containers, their health checks and their order |
| 4 | `docker/core/dynamicconfig/development-sql.yaml` | Core's local settings (workflow-id length limit) |
| 5 | `backend/Dockerfile` | Backend image. Its start command: migrate, load packs, serve |
| 6 | `backend/alembic/versions/*.py` | Bring the database schema up to date |
| 7 | `backend/app/cli.py`, then `services/packs.py` | Load rule and action packs into the catalog tables |
| 8 | `backend/app/main.py` | The API app: routers, middleware, metrics, tracing |
| 9 | `backend/app/worker.py` | The worker: Core workers, heartbeat schedule, optional consumer |
| 10 | `frontend/Dockerfile`, then `frontend/nginx.conf` | Build the console; serve it and forward `/api` to the backend |

### 3.2 A detection becomes an incident

```mermaid
sequenceDiagram
    autonumber
    participant U as Console / injector
    participant R as api/v1/incidents.py
    participant S as services/incident_service.py
    participant CC as core/core_client.py
    participant WF as workflows/incident.py
    participant A as activities/incidents.py
    participant DB as PostgreSQL

    U->>R: POST /api/v1/incidents/events (DetectionEventIn)
    R->>R: deps.py: sign-in + Admin/Operator role
    R->>S: accept_detection(event, actor)
    S->>DB: product_repo: environment exists? catalog_repo: rule enabled?
    S->>S: Safe Mode check for injected faults, then redaction.py on the pack
    S->>CC: start_workflow(id=incident:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS, start_signal=detection)
    S-->>U: 202 Accepted (workflow_id, grouping_key)
    CC->>WF: Core starts the workflow, or signals the open one
    WF->>A: create_incident(detection)
    A->>DB: incidents row (OPEN) + incident_events DETECTED + audit INCIDENT_DETECTED, one transaction
```

**How the files depend on each other:**
- **`schemas/incident.py`** shapes the request: `DetectionEventIn` needs an `entity`.
- **`workflows/lifecycle.py`** makes the deterministic workflow id. Every detection with the same product, environment, rule and entity reaches the same workflow, which is how repeats group.
- **`workflows/types.py`** defines `Detection`, the value that travels from the API to Core to the worker.
- **The worker:** the activity in `activities/incidents.py` runs there (registered by `worker.py`), not in the API.
- **Consumer path:** the Kafka consumer (`services/event_bus.py` and `services/detection_handler.py`, run by the worker when `EVENT_CONSUMER_ENABLED=true`) calls the same `accept_detection`.

### 3.3 The decision: what Aegis would have done

```mermaid
sequenceDiagram
    autonumber
    participant WF as workflows/incident.py
    participant RA as activities/remediation.py
    participant FF as services/feature_flags.py
    participant GI as services/gate_input.py
    participant DG as services/decision_gate.py
    participant OPA as policies/aegis/execution/decide.rego
    participant DB as PostgreSQL

    WF->>RA: propose_action(incident_id, decision_seq)
    RA->>FF: flag remediation.propose on for this environment?
    RA->>DB: incident, environment (mode), rule, action via catalog_repo
    RA->>GI: read_killswitch() in its own session (unreadable means ON), then build_gate_input()
    GI->>DB: agent_controls: pauses, forced shadow, allow-list, limits
    GI-->>RA: DecisionInput (schemas/gate.py validates it)
    RA->>DG: decide(input)
    DG->>OPA: POST /v1/data/aegis/execution/decide
    OPA-->>DG: SHADOW, check 4, would_be RUN, policy_version
    DG-->>RA: Decision (any failure: HOLD policy_unavailable)
    RA->>DB: one transaction: action_decisions, incident state and outcome, DECISION_RECORDED, ACTION_DECIDED, agent_runs + agent_steps
    RA-->>WF: ProposeResult (outcome, wait)
```

**How the files depend on each other:**

| File | What it decides or holds |
|---|---|
| `policies/aegis/execution/decide.rego` | The rules. `policies/aegis/meta.rego` holds the version that is recorded with each decision |
| `backend/app/schemas/gate.py` | The contract both sides agree on. It is exported to `contracts/decision-gate/*.json`, and a test fails if the export is stale |
| `backend/app/workflows/lifecycle.py` | How a decision changes the incident: SHADOW means LOGGED_ONLY, HOLD means HELD. Also the outcome wording key, and what a held incident waits for |
| `backend/app/models/decision.py` | Stores the full gate input. That is the shadow log reviewed before an environment leaves Shadow (BR-GOV-06) |

### 3.4 What happens next: repeats, holds, closing, categorising

The workflow (`workflows/incident.py`) then waits for whichever comes first:

| Event | Signal or timer | Activity called | Effect in the database |
|---|---|---|---|
| Same fault again | `detection` signal | `record_repeat` | `DETECTION_GROUPED` event, `detection_count` + 1, quiet timer restarts |
| Kill switch released | `killswitch_released` signal (sent by `services/incident_control.py`, from `make killswitch`) | `propose_action` again | `RELEASED` event + `INCIDENT_RELEASED` block if no longer held |
| Gate was unavailable | retry timer: 1, 2, 5, then 15 minutes (`lifecycle.py`) | `propose_action` again | New decision |
| Admin or Operator closes | `close_requested` signal (from `POST /incidents/{id}:close`) | `close_incident` | `CLOSED`; resolution record; `INCIDENT_CLOSED` + `RESOLUTION_RECORDED` blocks |
| Rule quiet for its window | quiet timer (the rule's `grouping_window_seconds`, 15 minutes for F01) | `close_incident` | Same, with reason `fault_cleared` |

After the close, people categorise the record:
- the call is `POST /incidents/{id}/resolution:categorise`, handled by `api/v1/incidents.py` and then `services/resolution_service.py`;
- it updates `fix_history` and writes a `RESOLUTION_CATEGORISED` event and block;
- `knowledge_eligible` (a generated column) becomes true only for "fixed by hand" or verified records. Those are what Phase 6's fix search will use.

### 3.5 The console's view

```mermaid
flowchart LR
    MAIN["main.tsx<br/>QueryClient + Router + SessionProvider"] --> APP["App.tsx<br/>routes"]
    SES["session.tsx<br/>mock sign-in, role, sign-out"] --> APP
    APP --> NAV["components/Navbar.tsx<br/>switcher, kill switch, user"]
    APP --> LIST["pages/IncidentsPage.tsx<br/>filters + list"]
    APP --> DET["pages/IncidentDetailPage.tsx"]
    SEL["selection.ts<br/>product and environment kept in the address"] --> NAV & LIST
    DET --> DP["DecisionPanel"] & TL["Timeline"] & RP["ResolutionPanel"] & AT["AuditTrail"]
    LIST & DET & NAV --> API["api/*.ts<br/>client.ts adds the token"]
    WORD["lib/wording.ts<br/>plain-language text"] --> DP & TL & LIST
    API -->|"fetch /api/v1/..."| NGINX["nginx (Docker) or Vite proxy (npm run dev)"]
```

- **Data:** every screen reads through TanStack Query, which polls every 5 or 10 seconds. Live updates (server-sent events) come later.
- **Requests:** `api/client.ts` adds the stored token to each request and turns API errors into `ApiError`.
- **Permissions:** the screens only *hide* what a role can't do. The API enforces it, in `backend/app/api/deps.py`.

### 3.6 Configuration: from `.env` to the code

```mermaid
flowchart LR
    EX[".env.example<br/>documents every setting"] -->|"copy once"| ENV[".env<br/>(git-ignored)"]
    ENV -->|"--env-file"| MK["Makefile"]
    MK --> DC["docker-compose.yml<br/>stops if a variable is missing"]
    DC -->|"env_file"| BE["backend + worker containers"]
    BE --> CFG["app/core/config.py<br/>Settings: no defaults"]
    ENV -->|"loadEnv"| VITE["frontend/vite.config.ts<br/>(npm run dev only)"]
    EX & ENV -->|"overlay"| TEST["backend/tests/conftest.py"]
```

- **No fallbacks.** No setting has a built-in default. A missing setting stops Compose or the backend and names it.
- **Two database ports.** `POSTGRES_HOST_PORT` (5433) is the port on your machine; `POSTGRES_PORT` (5432) is the port the backend uses inside Docker.

### 3.7 The audit ledger

| Who writes | When | Event types |
|---|---|---|
| `activities/incidents.py` | Incident created or closed, resolution recorded | `INCIDENT_DETECTED`, `INCIDENT_CLOSED`, `RESOLUTION_RECORDED` |
| `activities/remediation.py` | Every decision; holds and releases | `ACTION_DECIDED`, `INCIDENT_HELD`, `INCIDENT_RELEASED` |
| `services/resolution_service.py` | A person categorises a record | `RESOLUTION_CATEGORISED` |
| `services/packs.py` | A pack changes | `PACK_SYNCED` |
| `services/killswitch_service.py` | Kill switch set | `KILLSWITCH_CHANGED` |
| `services/auth_audit.py` | Sign-in, sign-out, access denied | `AUTH_SIGN_IN`, `AUTH_SIGN_OUT`, `AUTH_ACCESS_DENIED` |

**How a block is written.** All writers go through `repositories/audit_repo.py`:
1. It takes a PostgreSQL advisory lock, so concurrent writers queue on the chain tip.
2. It hashes the block with `core/crypto.py`. The hash covers sequence, time, event, actor, target, reason and payload.
3. It writes inside the caller's transaction, so the change and its block commit together.

**Verifying.** `services/audit_service.py` verifies the chain; `GET /audit/verify` and the console's Audit Ledger modal call it.

**Protection.** Migration `0009` adds a database trigger that rejects UPDATE, DELETE and TRUNCATE on `audit_blocks`.

### 3.8 Tests and CI

| What | Where | Needs |
|---|---|---|
| Policy tests, including the generated matrix | `policies/tests/`; cases from `policies/tools/generate_matrix.py` | `opa` binary (`make policy-test` runs it in the opa container) |
| Backend unit and API tests | `backend/tests/` (`conftest.py` sets up settings and fixtures) | Nothing for most; `TEST_DATABASE_URL` for 73 PostgreSQL tests. Sessions use an in-memory Redis, or the Redis in `TEST_REDIS_URL` (CI) |
| Activity tests with real gate semantics | `tests/fakes.py` wraps the oracle as a fake OPA | PostgreSQL |
| Executor tests against the mock product | `tests/mock_product.py` runs the mock in-process through httpx's ASGI transport, with a test signing key | PostgreSQL for the executor; nothing for the product client |
| Workflow tests | `tests/test_incident_workflow.py`, `tests/test_action_workflows.py` (incident, action and approval workflows together) | `AEGIS_WORKFLOW_TESTS=1` (Core's time-skipping test server) |
| Entra sign-in | `tests/test_entra_sign_in.py`, against a stand-in for Entra's endpoints | Nothing, except the full round trip (PostgreSQL) |
| Mock server tests | `mocks/ritesync-actions/test_mock.py` | Nothing |
| All of the above on every push and pull request | `.github/workflows/ci.yml` (GitHub Actions) | PostgreSQL service container in CI |

### 3.9 Approve and run (Phase 2)

```mermaid
sequenceDiagram
    autonumber
    participant IW as IncidentWorkflow
    participant AW as ActionWorkflow
    participant PW as ApprovalWorkflow
    participant EX as executor activities
    participant API as API
    participant P as Product endpoint

    IW->>IW: propose_action says request_approval
    IW->>AW: start child action:INCIDENT:1 on ritesync.actions
    AW->>EX: prepare_action (entity lock, parameters, precondition, approval row)
    AW->>PW: start child approval:ID
    API->>PW: decision signal (role, recent sign-in, reason, not barred)
    PW->>PW: record_approval_decision while still pending
    PW-->>AW: approved
    AW->>EX: execute_action
    EX->>P: precondition, then POST with signed token and Idempotency-Key
    AW->>EX: poll_execution every 5 s
    EX->>P: GET execution
    AW->>EX: finish_action verified
    AW-->>IW: verified
    IW->>IW: resolve_incident
```

1. **The proposal decides the next step.** `activities/remediation.py` adds `next_step` to its result:
   - `request_approval` when the gate says NEEDS_APPROVAL at check 6, 7 or 8;
   - `run` for RUN;
   - in both cases, only where flag `remediation.execute` is on (`workflows/lifecycle.py: next_step_for`).
2. **The incident workflow starts the action** as a child, `action:<incident>:<attempt>`, on the product's actions queue (`workflows/incident.py`). While it runs, the quiet-window close is suspended; detections still group.
3. **`prepare_action`** (`activities/executor.py`):
   - inserts an `action_runs` row, whose partial unique index lets one action hold an entity;
   - fills the parameters from the pack (`services/packs.py: fill_action_parameters`) and checks the precondition through `executor/product_client.py`;
   - opens an `approvals` row with the exact call, and sets the incident to Awaiting approval.
4. **`ApprovalWorkflow`** (`workflows/approval.py`) waits:
   - The API (`api/v1/approvals.py`, `services/approval_service.py`) checks role, recent sign-in, reason and that the decider didn't raise the incident. It then sends the `decision` signal and reads the row to say who won.
   - `activities/approvals.py` changes the approval only while it is pending.
   - Timers escalate it and expire it.
5. **`execute_action`** is the last check and the call:
   - the flag, then the kill switch and controls read live (`services/gate_input.py` with the approval);
   - the gate, recorded as a `pre_execution` decision;
   - the precondition again, then the kill switch once more;
   - then a token from `executor/signing.py` and the POST.

   Retries resend the same Idempotency-Key.
6. **Polling and finishing.** `poll_execution` asks the product how it went; `finish_action` records the result and releases the entity. The incident workflow then:
   - resolves a verified action (`activities/incidents.py: resolve_incident`);
   - closes a rejected one;
   - holds a refused one until release;
   - leaves a failed one for people.

### 3.10 Sign-in and sessions (Phase 2)

1. **Sign-in starts a session,** kept in Redis.
   - **Mock:** the console's sign-in screen posts an email and role to `/auth/dev-login`.
   - **Entra:** `/auth/login` redirects to Microsoft, and `/auth/callback` checks the answer (`services/oidc.py`).
   - **Either way,** `services/sessions.py: SessionStore.create` stores the session in Redis under the hash of a random id, with an expiry so Redis deletes it by itself, and the API sets the `__Host-aegis_session` cookie.
2. **Every request** goes through `api/deps.py: get_current_user`:
   - it resolves the cookie and slides the idle expiry, unless the console marks the request as background polling;
   - a request that changes something must carry `X-CSRF-Token`.

   Without a cookie, mock mode still accepts a bearer token, for scripts and tests.
3. **Sensitive endpoints** use `require_any_role(..., fresh=True)`. A sign-in older than 15 minutes gets `401 STEP_UP_REQUIRED`, and the console's `withFreshSignIn` (`frontend/src/session.tsx`) asks the person to confirm, then retries.

### 3.11 Stopping: kill switch and agent pause (Phase 2)

- **Kill switch:** `api/v1/killswitch.py` → `services/killswitch_service.py` writes the state and `KILLSWITCH_ACTIVATED` or `KILLSWITCH_RELEASED` in one transaction. Release signals held incidents, highest priority first (`services/incident_control.py`, `repositories/incident_repo.py: list_held`).
- **Agent pause:** `api/v1/agents.py` → `services/governance_service.py` sets `paused` on the agent's control for that scope. A new scope copies the allow-list and limits that applied there. The gate reads pauses live (check 2).
- **Environment mode:** `python -m app.cli set-mode` → `governance_service.set_environment_mode`, for Safe Mode environments only.

---

## 4. Folder and file reference

### Repository root

| File | What it does |
|---|---|
| `Makefile` | Docker commands from the root: `up` (waits, prints schema version), `ps`, `logs`, `down`, `reset`, `config`, `policy-test`, `killswitch`, `keys`, `set-mode` |
| `.secrets/` | Git-ignored. The local keys (action signing; the System Maps' secrets), made by `make up` or `make keys` and mounted read-only into the backend, worker and signals |
| `.env.example` | Every setting, with comments. Copy it to `.env` |
| `.env` | Your local settings. Git-ignored, never committed |
| `.gitignore` / `.gitattributes` / `.editorconfig` | What git ignores; LF line endings; editor indentation rules |
| `README.md` | **Stale:** describes another branch's `aegis-kb` layout. See section 7 |

### `.github/workflows/`

| File | What it does |
|---|---|
| `ci.yml` | GitHub Actions, on pull requests and on pushes to `main` / `aegis-foundation`. **Backend job:** lint, types, contract up to date, migrations render, all tests against a PostgreSQL service with workflow tests on, then contract and mock checks. **Policy job:** matrix up to date, `opa test` at 100% coverage, and a version bump required when a policy changes. **Frontend job:** `npm ci` and build |

### `docker/`

| File | What it does |
|---|---|
| `docker-compose.yml` | The base containers (database, redis, kafka and its one-shot `kafka-init`, core, opa, backend, worker, signals, web (the console, built from `AEGIS_WEB_DIR`, the aegisrite-web repository), and the knowledge service: kb-db-init, qdrant, tei, kb-migrate, kb-api, kb-worker), the one-shot `keygen` that creates any missing key before the backend starts, and the optional profiles `tools` (Core UI, Kafka UI) and `mocks` (RiteSync action mock). Pinned images, health checks, memory limits, localhost-only ports |
| `core/dynamicconfig/development-sql.yaml` | Core's dynamic settings for local use (workflow ids up to 255 characters) |
| `README.md` | How to run, stop, reset and try the stack |

### `policies/`: the decision gate

| File | What it does |
|---|---|
| `aegis/execution/decide.rego` | `aegis.execution.decide`: 10 ordered checks (TRD 6.4) plus `would_be` in Shadow (decision D3), and input validation where anything malformed holds. A person's approval satisfies checks 6, 7 and 8, never 5 (decision E2). The OPA server loads only `policies/aegis` |
| `aegis/meta.rego` | Policy version (`2026.10.2`), recorded with every decision. CI requires a bump when a policy changes |
| `tests/execution/decide_test.rego` | 33 hand-written tests, plus one test that checks every generated case |
| `tests/matrix/cases.json` | 2,419 generated cases, one per line: 2,304 matrix, 62 edge, 53 malformed |
| `tools/generate_matrix.py` | The independent oracle, written without seeing the policy. It produces `cases.json`; tests also use it as a fake OPA |

### `contracts/`: agreements with other systems

| File | What it does |
|---|---|
| `decision-gate/decide-input.v1.json`, `decide-output.v1.json` | The gate's input and output as JSON Schema, generated from `backend/app/schemas/gate.py` by `python -m app.schemas.gate` |
| `action-endpoint.v1.yaml` | OpenAPI 3.1 contract every product implements so Aegis can run actions in Phase 2: signed single-use tokens, idempotency, execution status, precondition check |

### `mocks/ritesync-actions/`

| File | What it does |
|---|---|
| `app.py` | Mock of the action-endpoint contract for A01. On every call it checks the token's Ed25519 signature against the keys at `AEGIS_JWKS_URL`, then audience, expiry, single use and idempotency. Table names `FAIL_ME` and `PRECONDITION_FAILS` script failures |
| `test_mock.py` | 14 tests of the mock's behaviour, with real signed tokens |
| `Dockerfile`, `requirements.txt` | Image for `make up PROFILE=mocks` |

### `backend/`: the API and the worker

**Top level**

| File | What it does |
|---|---|
| `Dockerfile` | Python 3.12 image. Starts with `alembic upgrade head`, then `python -m app.cli sync-packs`, then `uvicorn`. The worker uses the same image with `python -m app.worker` |
| `Makefile` | Developer commands: `venv`, `install`, `test`, `lint`, `typecheck`, `migrate`, `dev` |
| `requirements.txt` | Pinned-range dependencies: FastAPI, SQLAlchemy, Alembic, `temporalio`, OpenTelemetry, Prometheus client, jsonschema and others |
| `pyproject.toml` | Project metadata, ruff and mypy (strict) settings, pytest settings |
| `setup.py` | Older packaging stub, used by `make setup`. See section 7 |
| `alembic.ini`, `alembic/env.py`, `alembic/script.py.mako` | Migration tool setup. `env.py` reads the URL from settings and registers every model |

**`alembic/versions/`: the schema history, in order**

| Migration | What it adds |
|---|---|
| `0001_initial_schema` | `incidents`, `audit_blocks` |
| `0002_registry_and_idempotency` | `products`, `environments` (RiteSync + 3 environments), unique `source_event_id` |
| `0003_audit_actor_and_injected` | Ledger actor, target, reason and hash version; `incidents.injected` |
| `0004_feature_flags` | `feature_flags` (per product and environment) |
| `0005_rule_and_action_catalog` | `rules`, `actions` (filled from packs) |
| `0006_incident_lifecycle` | Incident lifecycle columns (`severity` becomes `priority`), the 13 BRD states, one open incident per grouping key, `incident_events`; P0 incidents closed as `migrated` |
| `0007_agents_and_decisions` | `agents` (4 seeded), `agent_controls` (A01 allowed on RiteSync), `killswitch_state` (off), `agent_runs`, `agent_steps`, `action_decisions`; flag `remediation.propose` on for LOCAL_STACK only |
| `0008_fix_history` | Resolution records with review fields and generated `knowledge_eligible`; backfills migrated incidents |
| `0009_audit_blocks_immutable` | Trigger rejecting UPDATE, DELETE and TRUNCATE on `audit_blocks` |
| `0010_approvals` | `approvals`; incident outcomes and close reasons for approval and execution; new timeline types; proposal decisions unique per number, pre-execution decisions numbered by attempt |
| `0011_action_runs` | `action_runs` with one live action per entity; `rules.action_parameters`; flag `remediation.execute` on for LOCAL_STACK only |

**`packs/`: product knowledge as data (TRD P3: no product names in code)**

| File | What it does |
|---|---|
| `ritesync/pack.yaml` | Pack identity: product `RITESYNC`, version |
| `ritesync/rules.yaml` | Rule F01 (provisional until RiteSync confirms): tier `auto`, priority HIGH, 15-minute window, maps to A01, and fills A01's `table` from its entity (`action_parameters`) |
| `ritesync/actions.yaml` | Action A01 Re-queue table: endpoint, parameter schema; precondition, verification and rollback still to come |
| `schemas/pack.schema.json` | What a valid pack looks like; checked on every load |

**`app/`: entry points**

| File | What it does |
|---|---|
| `main.py` | The FastAPI app: routers, error handlers, CORS, correlation ids, `/metrics`, tracing, `/health` |
| `worker.py` | The worker process. Two Core workers per product: `ritesync.incidents` (incident workflows) and `ritesync.actions` (action and approval workflows, the executor). Plus `aegis.system`. It also runs the heartbeat schedule, a metrics server and the optional Kafka consumer. It exits non-zero if a worker fails, so the container restarts |
| `cli.py` | Admin commands: `sync-packs`; `killswitch --on/--off --reason [--by]` (break glass); `set-mode` (Safe Mode environments only); `generate-signing-key`; `sign-out --email` (end every session of one person) |

**`app/core/`: shared infrastructure**

| File | What it does |
|---|---|
| `config.py` | `Settings`: every value from the environment or `.env`, no defaults; builds the database URL. Requires the `ENTRA_*` settings when `AUTH_PROVIDER=entra`. `ROLES` lists the five roles |
| `database.py` | Async SQLAlchemy engine and session factory |
| `redis.py` | The Redis client for sign-in sessions, connected on first use |
| `core_client.py` | The Core (Temporal) client, connected once with tracing. Queue names: `<product>.incidents`, `aegis.system` |
| `crypto.py` | Ledger hashing: canonical JSON, hash versions 1 (legacy) and 2 (actor, target, reason) |
| `security.py` | Signs and verifies the mock JWTs |
| `errors.py` | `AppError` and the uniform `{success, data, error}` response envelope |
| `logging.py` | JSON logs with correlation id, trace id and redacted extras |
| `redaction.py` | Removes secrets by key name (`password`, `token`, …) and inside text (`password=`, connection strings, bearer tokens) |
| `telemetry.py` | OpenTelemetry for FastAPI, SQLAlchemy and httpx. Exports only if `OTEL_EXPORTER_OTLP_ENDPOINT` is set |
| `metrics.py` | Prometheus counters and histograms: detections, detection-to-incident time, gate decisions and failures, closes, categorisations; from P2, approval-to-call time, approvals, actions, refusals and kill-switch refusals |

**`app/api/`: HTTP layer (thin; calls services and repositories)**

| File | What it does |
|---|---|
| `deps.py` | Sign-in check (`get_current_user`: session cookie with CSRF, or a mock bearer token), role checks (`require_any_role`, with `fresh=True` for a recent sign-in), DB session, session store, and the auth auditor that writes denials to the ledger |
| `wellknown.py` | `GET /.well-known/jwks.json`: Aegis's public key, which products verify action tokens with |
| `v1/auth.py` | `GET /auth/config`; mock `dev-login`, `dev-step-up`, `dev-token`; Entra `login`, `callback`, `step-up`; `GET /auth/me`, `/auth/session`; `POST /auth/logout`. All audited |
| `v1/incidents.py` | List with filters; detail, timeline, decisions, audit, resolution, approvals, actions; `:close` (refused while an action runs); `resolution:categorise`; `POST /events` (202) |
| `v1/approvals.py` | `GET /approvals`, `/approvals/{id}`; `POST :approve`, `:reject` (approver role, recent sign-in, reason, not the person who raised it) |
| `v1/products.py` | `GET /products`: registry with environments in order |
| `v1/catalog.py` | `GET /rules`, `GET /actions`: the loaded packs |
| `v1/agents.py` | `GET /agents`, `/agents/{key}`, `/agents/{key}/runs`, `/agents/{key}/controls`; `POST /agents/{key}:pause`, `:resume` |
| `v1/killswitch.py` | `GET /killswitch`; `POST /killswitch:activate`, `:release` |
| `v1/audit.py` | `GET /audit/blocks`, `GET /audit/verify`: read-only ledger |

**`app/services/`: business logic**

| File | What it does |
|---|---|
| `incident_service.py` | Accepts a detection: registry, rule and Safe Mode checks; redaction; signal-with-start of the incident workflow. 202, or 503 if Core is down |
| `detection_handler.py` | Kafka message to `incident_service`. Malformed or rejected messages are skipped as poison; Core down means retry |
| `event_bus.py` | Kafka publisher (used by the injector) and consumer (at-least-once, manual commits) |
| `decision_gate.py` | Calls OPA; every failure returns HOLD `policy_unavailable` |
| `gate_input.py` | Reads the kill switch (unreadable means on) and the agent's controls, counts actions in the last hour, and builds `DecisionInput`, with the approval for the last check |
| `feature_flags.py` | `is_enabled(flag, product, environment)`: most specific row wins, no row means off. Flags `remediation.propose`, `remediation.execute` |
| `incident_control.py` | Signals workflows: a user's close request (refused while an action runs); releases of the kill switch or a pause to held incidents, in priority order |
| `resolution_service.py` | Categorises a resolution record: note for "fixed by hand", reason for a change, audited |
| `killswitch_service.py` | Reads and sets the kill switch: `KILLSWITCH_ACTIVATED`, `KILLSWITCH_RELEASED` |
| `governance_service.py` | Agent pause and resume by scope; environment mode changes (Safe Mode only) |
| `approval_service.py` | Lists approvals; checks a decider and sends the decision to the approval's workflow, then reads who won |
| `sessions.py` | `SessionStore` on Redis: create, resolve (slide or expire), step up, revoke, revoke all of one person; cookie and CSRF helpers. Redis unreachable means 503 |
| `oidc.py` | Entra sign-in: PKCE, signed state cookie, code exchange, ID-token checks, groups to roles |
| `packs.py` | Reads, validates and syncs packs; disables what a pack drops; audits changes; fills action parameters |
| `auth_audit.py` | Writes sign-in, sign-out, step-up, session expiry and access denial to the ledger |
| `audit_service.py` | Verifies one block or the whole chain |

**`app/workflows/`: Core workflow code (deterministic, no I/O)**

| File | What it does |
|---|---|
| `incident.py` | `IncidentWorkflow`: create, decide, group repeats, hold and release, retry, quiet-window or user close; starts the action as a child and acts on how it ended; continue-as-new for long-lived incidents |
| `action.py` | `ActionWorkflow` (`action:<incident>:<attempt>`): prepare, approval, execute, poll, finish. `stop` cancels a pending approval |
| `approval.py` | `ApprovalWorkflow` (`approval:<id>`): `decision` and `cancel` signals, escalation and expiry. Generic, for later phases too |
| `heartbeat.py` | `AgentHeartbeatWorkflow`, started every 60 s by the `agent-heartbeat` schedule |
| `lifecycle.py` | Pure rules shared by workflows and activities: ids and queues, what a decision does to the incident, retry delays, next steps, action results |
| `types.py` | Dataclasses passed between the API, Core and activities |

**`app/activities/`: the steps that do I/O, run by the worker**

| File | What it does |
|---|---|
| `incidents.py` | `create_incident`, `record_repeat`, `close_incident` (also writes the resolution record), `resolve_incident` (verified action). Idempotent, one transaction each |
| `remediation.py` | `propose_action`: the remediation agent's proposal. Records the decision, state, timeline, audit and run history, and says what comes next. It has no product client, and a test checks that |
| `approvals.py` | `record_approval_decision`, `escalate_approval`, `expire_approval`, `cancel_approval`: each changes an approval only while pending |
| `executor.py` | `prepare_action`, `execute_action`, `poll_execution`, `finish_action`: the only activities that call products |
| `heartbeat.py` | `record_heartbeat`: stamps `agents.last_heartbeat_at` |

**`app/executor/`: calling products**

| File | What it does |
|---|---|
| `signing.py` | `Signer` and `LocalKeySigner` (Ed25519, refused in production); single-use action tokens; `verify` for tests |
| `product_client.py` | The action-endpoint client: precondition, start with Idempotency-Key, execution status. Temporary failures are retryable; refusals aren't |

**`app/models/`: database tables (SQLAlchemy)**

| File | Tables |
|---|---|
| `base.py` | Declarative base, created and updated timestamps |
| `product.py` | `products`, `environments` (mode, Safe Mode) |
| `incident.py` | `incidents`: states, outcome, grouping key, workflow ids |
| `incident_event.py` | `incident_events`: the timeline |
| `audit.py` | `audit_blocks`: the hash-chained ledger |
| `catalog.py` | `rules`, `actions` |
| `decision.py` | `action_decisions`: the shadow log |
| `agent.py` | `agents`, `agent_controls`, `agent_runs`, `agent_steps` |
| `killswitch.py` | `killswitch_state` (one row) |
| `fix_history.py` | `fix_history`: resolution records |
| `feature_flag.py` | `feature_flags` |
| `approval.py` | `approvals` |
| `action_run.py` | `action_runs`: one row per attempt to run an action |

**`app/repositories/`: database queries**

| File | What it does |
|---|---|
| `incident_repo.py` | List with filters (priority, then newest), decisions, resolution, action runs, held incidents in priority order |
| `incident_event_repo.py` | `IncidentTimeline`: lock an incident, append numbered entries, ignore redelivered events |
| `audit_repo.py` | Append under the ledger lock; list; list for one target |
| `catalog_repo.py` | Rules and actions by product and code |
| `product_repo.py` | Products and environments |
| `agent_repo.py` | Agents, decisions in the last 24 h, runs, and status (running, degraded, not deployed) |

**`app/schemas/`: API and contract shapes (Pydantic)**

| File | What it does |
|---|---|
| `incident.py` | Detection input, 202 response, incident, timeline, decision, resolution, close and categorise requests |
| `gate.py` | The gate contract. `python -m app.schemas.gate` writes `contracts/decision-gate/` |
| `audit.py` | `AuditActor` (user or system), ledger block read, verify response |
| `approval.py` | Approval, decision request and result, action run |
| `auth.py` | Roles, who may do what (`APPROVER_ROLES` and the rest), current user, session info |
| `agent.py`, `catalog.py`, `product.py`, `common.py` | Agents, controls, kill switch and pause requests; catalog; registry; response envelope |

**`app/scenarios/`**

| File | What it does |
|---|---|
| `inject_f01.py` | Injects an F01 fault: to Kafka by default, or `--via-api` |

**`tests/`**

| File | What it covers |
|---|---|
| `conftest.py` | Settings from `.env`; migrates the test database; empties tables and resets seeded state between tests; fake or real auth auditor; API clients, including an https `browser` that keeps the session cookie |
| `fakes.py`, `helpers.py`, `incident_helpers.py`, `mock_product.py` | Fake Core starter, oracle-backed gate, activity runner, sign-in helper, incident builders; the mock product in-process with a test signer |
| `test_action_workflows.py` | Incident, action and approval workflows together on Core's test server |
| `test_approve_and_run.py` | The executor against the mock, approvals through the API, refusals, kill switch under 2 s |
| `test_governance.py` | Kill switch and pause APIs, priority order, `set-mode` |
| `test_sessions.py`, `test_entra_sign_in.py` | Sessions, CSRF, timeouts, step-up; Entra against a stand-in |
| `test_signing_and_product_client.py` | Tokens, the public key set, the product client; only the executor calls products |
| `test_decision_gate.py` | Gate client fails closed; contract export up to date |
| `test_lifecycle.py` | Pure lifecycle rules, schema checks |
| `test_packs.py` | Pack validation and sync |
| `test_f01_ingestion.py` | Intake API: hand-off, grouping key, redaction, rejections, 503 |
| `test_detection_consumer.py` | Kafka handler: poison, retry |
| `test_incident_activities.py` | Create, group, close, resolution record |
| `test_remediation_agent.py` | Shadow decision, audit per decision, holds, flag, idempotency, no product calls |
| `test_incident_api.py` | List filters, story endpoints, categorise, close signal, agents, kill switch |
| `test_incident_workflow.py` | Workflow paths on Core's test server |
| `test_hardening.py` | Ledger refuses edits; sign-in auditing |
| `test_audit_ledger.py`, `test_auth_and_redaction.py`, `test_logging.py` | Chain integrity, auth and redaction, JSON logs |

### `frontend/`: the console

**Build and serve**

| File | What it does |
|---|---|
| `Dockerfile`, `nginx.conf` | Build with Node, then serve with nginx. `/api` and `/health` are forwarded to the backend, and every other path loads the app |
| `vite.config.ts` | Dev server: ports and proxy from the root `.env` |
| `package.json`, `package-lock.json`, `tsconfig*.json`, `tailwind.config.js`, `postcss.config.js`, `index.html` | Dependencies (React 18, React Router, TanStack Query, Tailwind, lucide icons) and build settings |

**`src/`**

| File | What it does |
|---|---|
| `main.tsx` | Mounts the app with the query client, router and session |
| `App.tsx` | Routes `/` (list), `/incidents/:id` (detail), `/approvals`, `/governance`; the sign-in screen (Microsoft, or email and role in mock mode) |
| `session.tsx` | The session: sign-in, sign-out, idle warning, "Confirm it's you" (`withFreshSignIn`), and who may do what (`canManage`, `canApprove`, `canStop`, `isAdmin`) |
| `selection.ts` | Selected product and environment from `?product=&env=` |
| `types/index.ts` | TypeScript types matching the API |
| `lib/wording.ts` | All plain-language text: states, outcomes, decision sentences, approvals, action results, timeline lines, categories, durations, names |
| `api/client.ts` | Fetch wrapper: session cookie, CSRF token, background marker for polling, correlation id, error handling |
| `api/incidents.ts`, `api/registry.ts`, `api/auth.ts`, `api/audit.ts`, `api/governance.ts` | One function per API call |
| `pages/IncidentsPage.tsx` | Filters (scope, state, priority, tier, needs categorising), list columns, Simulate (Safe Mode + Admin/Operator only) |
| `pages/IncidentDetailPage.tsx` | Incident header, close form, decision, approval, action, resolution, timeline, evidence, audit trail |
| `pages/ApprovalsPage.tsx` | Pending approvals, and recent decisions |
| `pages/GovernancePage.tsx` | Kill switch, remediation agent pauses, environment modes |
| `components/Navbar.tsx` | Header: navigation with the pending-approvals count, product and environment switcher, kill switch, Audit Ledger, user and sign-out |
| `components/ApprovalCard.tsx` | One approval: the exact call, why, precondition, deadlines, approve and reject |
| `components/ActionRunsPanel.tsx` | Each attempt to run the incident's action |
| `components/KillSwitch.tsx` | The kill switch, with reason and confirmation |
| `components/DecisionPanel.tsx` | What Aegis decided, or in Shadow would have done; why, would-be result, policy version, inputs |
| `components/Timeline.tsx` | Incident timeline |
| `components/ResolutionPanel.tsx` | Resolution record and category picker |
| `components/AuditTrail.tsx` | Ledger blocks for this incident |
| `components/AuditLedgerModal.tsx` | Whole-ledger view and chain verification |
| `components/Badges.tsx`, `InjectedBadge.tsx`, `UtcTime.tsx` | State, priority, tier and "needs categorising" badges; Injected marker; UTC time with local time on hover |

### `project-docs/` and `project-management/`

| Path | What it is |
|---|---|
| `project-docs/aegis-agent-delivery-plan.md` | The 12-phase plan and the agent design (QA agent, Code Reviewer) |
| `project-docs/p1-shadow-healing/implementation-guide.md` | Phase 1 design, decisions D1–D15, stories, sprint plan |
| `project-docs/p1-shadow-healing/runbook.md` | What to do when the worker, Core, OPA, the kill switch or a pack fails |
| `project-docs/p1-shadow-healing/action-contract-guide.md` | For the RiteSync team: implementing A01 |
| `project-docs/p2-approve-and-run/implementation-guide.md` | Phase 2 design, decisions E1–E13, stories, choices made while building |
| `project-docs/p2-approve-and-run/runbook.md` | The demo script; stuck actions, product down, missing key, stuck approvals, sessions |
| `project-docs/codebase-guide/README.md` | This guide |
| `project-management/decision-log.md` | Every decision, by date and phase |
| `project-management/p0-foundation-slice/` | Phase 0 stories, status and verification report |
| `project-management/p1-shadow-healing/` | Phase 1 README (with build status), `status.json`, nine stories |
| `project-management/p2-approve-and-run/` | Phase 2 README (with build status), `status.json`, eight stories |
| `project-management/status.schema.json` | The shape every `status.json` must follow |

### `.agent/`, `.guidelines/`, `.specialists/`

Instructions for AI coding assistants working in this repository:
- **`.agent/rules`:** role rules (builder, planner, reviewer, tester, …).
- **`.guidelines`:** coding standards, workflow and checklists, plus `learnings/`.
- **`.specialists`:** role prompts (architect, code reviewer, UX, …).

They don't affect how the application runs.

---

## 5. Data model

```mermaid
erDiagram
    products ||--o{ environments : has
    products ||--o{ rules : "pack defines"
    products ||--o{ actions : "pack defines"
    environments ||--o{ incidents : "raised in"
    incidents ||--o{ incident_events : "timeline"
    incidents ||--o{ action_decisions : "decided"
    incidents ||--o| fix_history : "resolution record"
    agents ||--o{ agent_controls : "scoped controls"
    agents ||--o{ agent_runs : "run history"
    agent_runs ||--o{ agent_steps : "steps"
    incidents ||--o{ agent_runs : "about"
    products ||--o{ feature_flags : "per product or environment"
    incidents ||--o{ approvals : "asks a person"
    action_decisions ||--o{ approvals : "the decision that asked"
    incidents ||--o{ action_runs : "attempts"
    approvals ||--o| action_runs : "approves"
```

**Tables outside the diagram:**
- `audit_blocks` stands alone: append-only, chained by hash, pointing at targets by type and id.
- `killswitch_state` is a single row.
- Console sign-in sessions are not in PostgreSQL: Redis holds them under the hash of the session id, and deletes them itself an hour after they end.
- Core keeps its own data in the `temporal` and `temporal_visibility` databases; the application never queries them.

---

## 6. Where to change what

| To… | Change | Then |
|---|---|---|
| Add or change a rule or action | `backend/packs/<product>/*.yaml`; bump `version` in `pack.yaml` | Restart the backend; the change is audited as `PACK_SYNCED` |
| Change what the gate decides | `policies/aegis/execution/decide.rego`; bump `policies/aegis/meta.rego` | If the rules changed, update `policies/tools/generate_matrix.py` (someone else should), regenerate, run `make policy-test` |
| Change what the gate is given | `backend/app/schemas/gate.py` and `services/gate_input.py` | `python -m app.schemas.gate`; update the Rego validation and the oracle |
| Change the database | New file in `backend/alembic/versions/` and the model in `app/models/` | Check `alembic upgrade head --sql` and downgrade render; `make up` applies it |
| Change how an incident behaves over time | `backend/app/workflows/incident.py` (use `workflow.patched()` once released), `lifecycle.py` | Run the workflow tests with `AEGIS_WORKFLOW_TESTS=1` |
| Add an API endpoint | `app/api/v1/*.py`, a schema, a service or repository | Add tests in `backend/tests/` |
| Add console wording | `frontend/src/lib/wording.ts` | `npm run build` |
| Switch a feature on or off for an environment | A migration that changes `feature_flags` | The UI for flags comes in Phase 3 |
| Change who may approve, stop or resume | `backend/app/schemas/auth.py` (role tuples); the console's `session.tsx` mirrors them | Tests in `test_auth_and_redaction.py` |
| Point an environment at a product's action endpoint | `ACTION_ENDPOINTS` in `.env` | Restart the worker |
| Let an environment run approved actions | `make set-mode` (Safe Mode only) and flag `remediation.execute` | Other environments wait for P4's mode-change requests |

---

## 7. Known gaps and stale items

- **Root `README.md` describes another branch.** It covers the `aegis-kb` knowledge-service layout, not this code. It should be rewritten to point here.
- **`backend/setup.py` is out of date.** Its dependency list predates Phase 1; `requirements.txt` and `pyproject.toml` are current. It's only used by `make setup`.
- **Waiting on others:**
  - **RiteSync:** confirm F01, define A01's precondition, verification and rollback, and say what A04 is (see `project-docs/p1-shadow-healing/action-contract-guide.md`).
  - **Identity:** the Entra app registration and the group-to-role map. Entra sign-in is tested only against a stand-in until then.
  - **Platform and Security:** the vault. Until it exists, a local key file signs action tokens, and it is refused in production.
- **Not built yet, by design:**
  - retries with backoff, autonomous runs, Teams approvals and mode-change requests (P4);
  - the Agents screen, and a second Admin to loosen a control (P3);
  - AI (P5);
  - the TRD's database schemas and row-level security (before staging);
  - Core's own SDK metrics.
- **Before staging:** separate least-privilege database roles for the application. The database owner can still disable the ledger trigger.
