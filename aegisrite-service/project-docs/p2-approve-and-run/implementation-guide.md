# Phase 2 · Approve and Run: Implementation Guide

**Status:** Approved and built, 12 Oct 2026. The product owner said to proceed, taken as approval of E1–E7 as written. This guide matches the build; choices made while building are in section 19 and the decision log. Build status: [project-management/p2-approve-and-run](../../project-management/p2-approve-and-run/README.md).
**Phase:** P2 of the [delivery plan](../aegis-agent-delivery-plan.md). Sprints S6–S7, BRD release R3.
**Builds on:** Phase 1 (Shadow healing), on branch `aegis-foundation`. See the [codebase guide](../codebase-guide/README.md) for what exists.
**Sources:** Aegis BRD, TRD and Architecture Document (8 Oct 2026). "TRD §6.3" means section 6.3 of the TRD; the TRD has no requirement IDs.

---

## 1. What ships

**An operator approves an action in the console. Aegis runs it on the product, checks that it worked, and can be stopped at any moment.**

This is the first phase in which Aegis changes something in a product. In the TRD architecture diagram, it fills in four blocks:
- **aegis-executor**, the only caller of product actions;
- **Microsoft Entra ID** sign-in;
- the **Secrets vault**, for the key that signs action tokens;
- the **product action endpoints**.

It also extends the console, **aegis-api** and **aegis-workers**.

### Demo, in LOCAL_STACK at sprint review

1. An Admin switches LOCAL_STACK from Shadow to **Supervised**, giving a reason. This is audited (decision E1).
2. An Operator signs in, through Entra or mock sign-in, which share the same session layer. They inject F01 on `STG_O2C_ORDERS`.
3. Within seconds the incident shows **Awaiting approval**. The **Pending approvals** list shows the request, with:
   - the incident, environment, action and entity;
   - an exact preview of the call;
   - the precondition result, checked live against the product (BR-APR-01).
4. A second person (On-Call, or another Operator) is asked to sign in again, because their last sign-in was over 15 minutes ago (BR-AUTH-06). They approve with a reason.
5. Within 10 seconds Aegis:
   - checks the gate again and re-checks the precondition;
   - signs a single-use token;
   - calls A01 on the mock RiteSync endpoint;
   - polls until the product reports the action succeeded.

   The incident becomes **Resolved**. Its resolution record says the action ran and was verified, and it is eligible as fix knowledge.
6. A second F01 arrives and waits for approval. An Admin turns the **kill switch** on, and then the action is approved. It is refused at its last check, nothing reaches the product, and the incident shows "Held: kill switch is on". Releasing the switch, which takes an Admin and a fresh sign-in, re-evaluates held incidents in priority order (BR-GOV-04).
7. Two refusals:
   - the Operator who injected the fault tries to approve its action, and is refused;
   - a replayed action token is refused by the product.
8. The audit ledger verifies. Every request, approval, execution and result has its own block.

### Done when

- **Kill switch:** once on, no executor calls a product, measured at under 2 seconds (TRD §18.2).
- **Refusals:** self-approval is refused, and token replay is refused by the product.
- **Approval to call:** under 10 seconds for 95% of actions, measured by `aegis_approval_to_call_seconds` (TRD §18.2).
- **Audit:** every approval request, decision, execution and result has its own ledger block, checked by an integration test.
- **Demo:** section 1 runs end to end in LOCAL_STACK.

---

## 2. Scope

### Builds (from the delivery plan)

| # | Feature | Where |
|---|---|---|
| 1 | Approval workflow: reason required, no self-approval, fresh sign-in | §7 |
| 2 | Executor with signed single-use tokens | §8 |
| 3 | Precondition re-check and verification | §8 |
| 4 | Kill switch: activate and release from the console | §9 |
| 5 | Agent pause and resume, by scope | §9 |

### Carried in

| Item | Source | In P2 as |
|---|---|---|
| Entra sign-in and session timeouts | Decision D7 (approved) | §6 |
| A fresh sign-in for sensitive actions | BR-AUTH-06, needed for approvals | §6 |
| Escalation of unanswered approvals | BR-APR-06, BRD §6.5 | §7: in the console and the ledger; Teams in P4 |
| Allowing one Safe Mode environment out of Shadow | Needed so anything can run | §3, decision E1 |

### Not in Phase 2

| Not built | Comes in |
|---|---|
| Teams approval cards and alerts | P4 |
| Autonomous mode, retries with backoff, mode-change requests with evidence | P4 |
| Limits, windows and freezes in the console; the Agents screen; a second Admin to loosen a control | P3 |
| Per-environment role scopes (RBAC admin) | Platform stream (BRD R0) |
| Product signal connectors; F01 from real signals | Platform stream |
| Live updates (SSE); the console keeps polling | Later |
| HMAC ledger, TRD database schemas, row-level security | Before staging |

---

## 3. Decisions in this guide

| # | Decision | Why | Sign-off |
|---|---|---|---|
| E1 | **LOCAL_STACK moves to Supervised** through an audited admin command, `python -m app.cli set-mode`. The command refuses any environment that isn't Safe Mode, so STALLION_PROD and SUMMIT_PROD stay in Shadow until P4's mode-change process. Execution also needs a new flag, `remediation.execute`, on for LOCAL_STACK only. | Nothing runs in Shadow (gate check 4). Supervised is exactly "approve and run": every action waits for a person (BRD §6.1). | **Yes** |
| E2 | **An approval satisfies gate checks 6, 7 and 8:** limit or window, Supervised with an Auto-tier action, and Approve tier. It never overrides check 5: an action that is disabled or not on the allow-list doesn't run, and no approval is offered for it. Policy version `2026.10.2`. | As written in TRD §6.4, checks 5–7 ignore approvals. An approved Auto-tier action in Supervised would get NEEDS_APPROVAL again at its last check and never run. BRD §6.2 says these cases "wait for approval", so an approval must release them. BRD §6.3 says only *enabled* actions ever run. | **Yes**: it reads the TRD to make P2 possible |
| E3 (revised 13 Oct) | **Sign-in sessions are stored in Redis** (TRD §12.1), which deletes ended sessions by itself. A seventh local container. *Originally PostgreSQL; changed at the product owner's request.* | Expired sessions clean themselves up, with no purge job. Sessions are kept on disk, so a Redis restart signs nobody out; if Redis is down, sign-in fails closed (503). | **Approved** |
| E4 | **Entra sign-in is built against the OpenID Connect standard** (authorisation code with PKCE, groups mapped to roles). It is tested end to end only once the Entra app registration exists. Mock sign-in stays for LOCAL_STACK and uses the same session layer: cookie, CSRF, timeouts and fresh sign-in all behave identically. | The registration is an Identity-team task that isn't done yet. Building the session layer against the mock means everything except the Entra hop is proven now. | **Yes** |
| E5 | **Action tokens are signed through a `Signer` interface.** LOCAL_STACK uses an Ed25519 key file created by `python -m app.cli generate-signing-key` and kept out of git; it is refused when `APP_ENV=production`. The vault-backed signer is added once Platform chooses HashiCorp or OCI Vault. The public key is published at `/.well-known/jwks.json`. | TRD §16.4 wants the key to stay in the vault, but which vault is still an open TRD decision. This keeps P2 moving without weakening production. | **Yes** |
| E6 | **Approval timing: escalate after 4 hours, expire after 24 hours** (BRD §6.5). An expired approval returns the incident to Open. A rejected approval closes the incident, reason `approval_rejected`, and its resolution record is flagged for categorising. | The BRD contradicts itself: BR-APR-06 says expire at 4 hours. A rejection is a person deciding not to act; an expiry is nobody deciding. | **Yes** |
| E7 | **Roles.** Add **OnCall** and **SecOps** to Admin, Operator and CodeOwner. Under the BRD matrix:<ul><li>approve or reject: Admin, Operator, OnCall;</li><li>turn the kill switch on: Admin, Operator, OnCall, SecOps;</li><li>turn it off: Admin only;</li><li>pause an agent: Admin, Operator, OnCall, SecOps;</li><li>resume an agent: Admin only.</li></ul>Approval rights apply to every environment until per-environment role scopes exist. | BRD §2.3 permission matrix. Per-environment scopes need the RBAC admin, which isn't scheduled in the agent plan. | **Yes** |
| E8 | The executor runs in the **worker container**, on its own Core task queue `<product>.actions` (TRD §7.2). In staging and production the same image runs as a separate deployment, the only one allowed to reach product endpoints. | No new local container (decision D1: count to be optimised later), but the code and queue are already separate. | No |
| E9 | Product endpoint addresses per environment come from `.env` (`ACTION_ENDPOINTS`, JSON). An environment with no entry can't execute: HOLD, reason `endpoint_unconfigured`. | Addresses are deployment configuration; all configuration comes from `.env`. | No |
| E10 | **"Verified" means the product reports `succeeded`** until RiteSync defines a stronger check for A01. A succeeded action resolves the incident; a failed one marks it **Failed** for people to act on. Retries are P4. | The contract has only the execution status (TRD §15.5); A01's verification is still owed by RiteSync. | No |
| E11 | **One action per entity at a time** (Architecture §4.6 rule 2). A unique index on running action runs per product, environment and entity makes a second action on the same table wait. | Two actions on one table at once could fight each other. | No |
| E12 | **Kill switch:** global, as the BRD defines it. It is read live in the same step as the call, so any call that starts after the switch flips is refused. A call already accepted by the product can't be recalled; the runbook covers that. | BR-GOV-01–04, TRD §18.2. | No |
| E13 | Escalation in P2 is a "Needs attention" flag in the console and an `APPROVAL_ESCALATED` block. Teams messages come in P4. | Teams is P4 in the delivery plan. | No |

---

## 4. Architecture for P2

### Blocks on the TRD diagram

| Block | P2 change |
|---|---|
| Console users | Pending approvals, approve and reject, a Governance page (kill switch, agent pause), session-expiry warning, sign-in-again prompt |
| Microsoft Entra ID | OIDC sign-in, with Entra groups mapped to roles (§6) |
| aegis-api · edge | Server-side sessions, cookie and CSRF; approvals, kill-switch and agent-pause endpoints; `/.well-known/jwks.json` |
| aegis-workers | `ApprovalWorkflow`, `ActionWorkflow`; `IncidentWorkflow` gains Awaiting approval, Executing, Resolved and Failed |
| aegis-executor | New, on queue `<product>.actions`: last gate check, precondition, signed call, poll, verify |
| aegis-audit | New events (§13.2) |
| PostgreSQL | `approvals`, `action_runs`; new incident states and outcomes |
| Temporal DB | The new workflows |
| Secrets vault | The action signing key: a local file in LOCAL_STACK, the vault later (E5) |
| Product action endpoints | Called for real: the mock in LOCAL_STACK, RiteSync's own once it is built |
| Redis | Console sign-in sessions, deleted by Redis itself once ended (E3, revised) |

### Containers

- **Default (seven):** frontend, backend, worker, database, opa, core, and from Phase 2 **redis** for sign-in sessions (E3, revised).
- **What changes:** the worker also polls `ritesync.actions`.
- **The demo** needs the mock RiteSync endpoint, so it runs `make up PROFILE=mocks`.

### Approve and run, step by step

```mermaid
sequenceDiagram
    autonumber
    participant IW as IncidentWorkflow
    participant AW as ActionWorkflow
    participant PW as ApprovalWorkflow
    participant EX as Executor activities
    participant OPA as Decision gate
    participant P as RiteSync action endpoint
    participant U as Approver (console)

    IW->>OPA: propose: Supervised and Auto tier
    OPA-->>IW: NEEDS_APPROVAL, check 7
    IW->>AW: start child action:INCIDENT:1
    AW->>EX: prepare: action run, entity lock, live precondition
    EX->>P: GET precondition (signed token)
    AW->>PW: start child approval:ID
    PW-->>U: shows in Pending approvals
    U->>PW: approve with reason (fresh sign-in, not the requester)
    PW-->>AW: approved by U
    AW->>EX: execute
    EX->>OPA: decide again, approval present
    OPA-->>EX: RUN, check 10
    EX->>P: precondition again, then POST action with signed token and Idempotency-Key
    P-->>EX: 202, execution id
    AW->>EX: poll until finished
    EX->>P: GET execution
    P-->>EX: succeeded
    AW-->>IW: verified
    IW->>IW: Resolved, resolution record verified
```

### Kill switch, step by step

```mermaid
sequenceDiagram
    autonumber
    participant A as Admin or Operator
    participant API as aegis-api
    participant DB as PostgreSQL
    participant EX as Executor activities
    participant IW as Held incidents

    A->>API: POST killswitch activate, with reason
    API->>DB: state ON and KILLSWITCH_ACTIVATED block, one transaction
    EX->>DB: read the switch live, just before every call
    EX-->>EX: ON, so HOLD and no call
    A->>API: POST killswitch release (Admin, fresh sign-in)
    API->>DB: state OFF and KILLSWITCH_RELEASED block
    API->>IW: killswitch_released, highest priority first
```

---

## 5. Data model changes

Two Alembic revisions: `0010_approvals` and `0011_action_runs`.

### Sessions, in Redis (E3, revised)

| Key | Holds |
|---|---|
| `aegis:session:<sha256 of the session id>` | A hash: id, provider, subject, email, name, roles, `auth_time` (last full sign-in), created, last seen, idle and absolute expiry (BR-AUTH-05), and once ended, when and why. The id itself exists only in the browser cookie. Redis deletes the key an hour after the absolute limit, or an hour after the session ends |
| `aegis:user-sessions:<email>` | The person's session hashes, so an Admin can end them all (`python -m app.cli sign-out`) |

The CSRF token isn't stored: it is an HMAC of the session id with `SESSION_SECRET`.

### New tables

**`approvals`**

| Column | Notes |
|---|---|
| `incident_id`, `decision_id` | The incident and the gate decision that asked for approval |
| `action_code`, `entity`, `parameters` | What would run |
| `preview` | The exact call, shown to the approver (BR-APR-01) |
| `precondition_ok`, `precondition_reason`, `precondition_checked_at` | Checked live when the request is opened |
| `requested_by` | The agent's system identity, or the person who asked |
| `state` | `pending`, `approved`, `rejected`, `expired`, `cancelled` |
| `decided_by`, `decided_at`, `decision_reason` | Reason required for both approve and reject (BRD §6.5) |
| `escalated_at`, `expires_at` | 4 hours and 24 hours (E6) |
| `workflow_id` | `approval:<id>` |

**`action_runs`** (one per attempt; TRD §14.1 `ops.action_run`)

| Column | Notes |
|---|---|
| `incident_id`, `approval_id` | |
| `action_code`, `product`, `environment`, `entity`, `parameters` | |
| `idempotency_key` | Unique. `action:<incident>:<n>` (TRD §6.9) |
| `status` | `pending` (prepared, waiting for approval or the executor), `refused`, `precondition_failed`, `running`, `succeeded`, `failed`, `abandoned` |
| `refusal_reason` | The gate's reason when the last check didn't say RUN |
| `pre_execution_decision_id` | The second gate decision |
| `execution_id`, `token_jti` | From the product, and the token used |
| `started_at`, `finished_at`, `detail` | `detail` is redacted |

A partial unique index on (`product`, `environment`, `entity`) where status is `pending` or `running` allows one live action per entity (E11).

### Changes

| Table | Change |
|---|---|
| `incidents` | Outcome gains `awaiting_approval`, `rejected`, `expired`, `refused`, `precondition_failed`, `ran_verified`, `ran_failed`. Close reason gains `approval_rejected` and `action_verified`. The states `AWAITING_APPROVAL`, `EXECUTING`, `RESOLVED` and `FAILED` already exist |
| `fix_history` | On a verified action: `resolution_type = action`, `verified = true`, `review_status = not_required`, so `knowledge_eligible` becomes true |
| `action_decisions` | Second-check decisions use `phase = pre_execution` |
| `rules` (pack) | `action_parameters`: how to fill the action's parameters, e.g. F01 → A01 `{table: "{entity}"}` |
| `feature_flags` | `remediation.execute`, on for LOCAL_STACK only (E1) |
| `incident_events` | New types: `APPROVAL_REQUESTED`, `APPROVAL_DECIDED`, `APPROVAL_ESCALATED`, `APPROVAL_EXPIRED`, `ACTION_STARTED`, `ACTION_SUCCEEDED`, `ACTION_FAILED`, `ACTION_REFUSED`, `RESOLVED` |

---

## 6. Sessions and sign-in (stories S1, S2)

### Session layer (TRD §16.1, with E3)

- **Cookie.** The browser holds only a `__Host-aegis_session` cookie (Secure, HttpOnly, SameSite=Lax). Tokens never reach the browser. Redis stores only the session id's SHA-256 hash, and deletes ended sessions by itself.
- **Redis down.** Sign-in fails closed: every request with a session cookie answers 503 `SESSIONS_UNAVAILABLE`, and nobody is let in.
- **CSRF.** State-changing requests must send `X-CSRF-Token`, an HMAC of the session id with `SESSION_SECRET`, which `GET /auth/session` returns.
- **Timeouts.** 30 minutes idle and 12 hours absolute (BR-AUTH-05). The idle expiry slides at most once a minute. `/auth/session` returns both expiries, so the console warns 2 minutes before the idle timeout. Requests the console makes on its own (polling) carry `X-Aegis-Background: 1` and don't count as activity.
- **Fresh sign-in (BR-AUTH-06).** These commands need `auth_time` within 15 minutes:
  - approve and reject;
  - release the kill switch;
  - change mode;
  - resume an agent.

  Otherwise they answer `401 STEP_UP_REQUIRED`.
  - **Mock mode:** the console asks the user to confirm, which resets `auth_time`.
  - **Entra mode:** it signs in again with `max_age=0`.
- **Scripts.** Bearer dev tokens remain only when `AUTH_PROVIDER=mock`, for tests and the F01 injector.
- **Audit.** Sign-in, sign-out and expiry are already audited; P2 adds `AUTH_SESSION_EXPIRED` and `AUTH_STEP_UP`.

### Entra (E4)

| Endpoint | Does |
|---|---|
| `GET /auth/login` | Redirects to Entra: authorisation code with PKCE, `state` and `nonce` |
| `GET /auth/callback` | Exchanges the code, validates the ID token against Entra's key set, maps groups to roles, creates the session |
| `POST /auth/logout` | Revokes the session and redirects to Entra sign-out |
| `GET /auth/step-up` | Signs in again with `max_age=0` |

**Settings in `.env`.** The `ENTRA_*` settings are required only when `AUTH_PROVIDER=entra`:
- `ENTRA_TENANT_ID`, `ENTRA_CLIENT_ID`, `ENTRA_CLIENT_SECRET`, `ENTRA_REDIRECT_URI`;
- `ENTRA_ROLE_GROUPS`, a JSON map from group object id to role;
- `SESSION_IDLE_MINUTES` and `SESSION_ABSOLUTE_HOURS`.

**Libraries.** `httpx`, plus PyJWT for checking ID tokens (python-jose was dropped: CVE-2024-33663).

---

## 7. Approvals (story S3)

### When an approval is requested

The incident workflow opens an approval only when the gate says NEEDS_APPROVAL for:
- **check 6:** a limit or time window;
- **check 7:** Supervised mode with an Auto-tier action;
- **check 8:** an Approve-tier action.

Check 5 (action not allowed) never opens an approval. The incident shows "An Admin must enable A01 for the remediation agent first", which is handled in P3.

### `ApprovalWorkflow` (TRD §6.3)

- **Id:** `approval:<id>`, started by `ActionWorkflow`.
- **Deciding.** The API sends approve or reject to the workflow as the `decision` signal, then reads the approval to learn who won: 200, 409 `ALREADY_DECIDED`, or 202 while it is still being recorded.
  - **First decision wins:** the workflow is the only writer, and its activity records a decision only while the approval is pending.
  - **Checks:** the decider must hold an approval role (E7), must give a reason, must have signed in within the last 15 minutes, and must be neither `requested_by` nor `raised_by` (the person who injected the incident). The workflow ignores anyone barred, too.
  - **Why a signal:** Core's time-skipping test server can't be relied on for updates; the signal keeps the guarantee and stays testable.
- **Cancelling.** A `cancel` signal (the incident is being closed) ends a pending approval.
- **Timers.** Escalate after 4 hours, expire after 24 hours (E6).

| Result | Incident becomes | Resolution |
|---|---|---|
| Approved | Executing (§8) | — |
| Rejected | Closed, `approval_rejected` | Record flagged for categorising |
| Expired | Open, `expired` | Watched until quiet or the next detection |

### API (TRD §15.2)

| Method and path | Who |
|---|---|
| `GET /approvals?state=pending` | All roles that can view incidents |
| `GET /approvals/{id}` | Same |
| `POST /approvals/{id}:approve` (body: reason) | Admin, Operator, OnCall; fresh sign-in; not the requester |
| `POST /approvals/{id}:reject` (body: reason) | Same |

---

## 8. Executor (story S4)

Everything here runs on `<product>.actions`, using the remediation agent's identity.

| Step | Activity | Does |
|---|---|---|
| 1 | `prepare_action` | Creates the action run with its idempotency key, takes the entity lock (E11), fills the parameters from the pack mapping, checks the precondition live and records the result |
| 2 | (approval, §7) | — |
| 3 | `execute_action` | In one activity, and in this order:<ol><li>checks flag `remediation.execute`;</li><li>reads the kill switch and controls live;</li><li>asks the gate with the approval present, recorded as a `pre_execution` decision;</li><li>re-checks the precondition (BR-APR-04);</li><li>reads the kill switch once more;</li><li>signs a token (`aud`, `act`, `inc`, `env`, `entity`, `approval_id`, `jti`, `exp` = 60 s);</li><li>sends `POST /aegis/actions/{code}` with the `Idempotency-Key`.</li></ol>Anything other than RUN means no call |
| 4 | `poll_execution` | `GET /aegis/actions/executions/{id}` with a fresh token. The workflow waits 5 seconds between polls, up to the action's time limit |
| 5 | `finish_action` | Records the result, releases the entity lock, and updates the incident and resolution record |

| Result | Incident | Ledger |
|---|---|---|
| Refused at the last check (kill switch, pause, not RUN) | Held, waiting for release, then checked again | `ACTION_REFUSED` |
| Precondition no longer holds | Open; re-evaluated after a minute, which opens a new approval | `ACTION_PRECONDITION_FAILED` |
| Product says succeeded | **Resolved**, `action_verified` | `ACTION_EXECUTED`, `ACTION_VERIFIED` |
| Product says failed, or the time limit passes | **Failed**; the console shows Needs attention | `ACTION_EXECUTED`, `ACTION_FAILED` |

### Talking to products

- **The client.** `executor/product_client.py` builds URLs from `ACTION_ENDPOINTS` (E9) and the action's `endpoint_path`. Timeouts come from `.env`. HTTP retries reuse the same idempotency key, so the product never runs an action twice (TRD §6.9).
- **The signer.** `executor/signing.py` defines the `Signer` interface. `LocalKeySigner` reads `ACTION_SIGNING_KEY_FILE` and refuses to start when `APP_ENV=production` (E5). `GET /.well-known/jwks.json` serves the public key.
- **The mock.** `mocks/ritesync-actions` gains signature checking against `AEGIS_JWKS_URL`, so the demo proves the whole token chain.

---

## 9. Kill switch and agent pause (story S5)

| Method and path | Who | Notes |
|---|---|---|
| `POST /killswitch:activate` (body: reason) | Admin, Operator, OnCall, SecOps | Confirmation dialog in the console. Takes effect at once (E12) |
| `POST /killswitch:release` (body: reason) | Admin; fresh sign-in | Signals every held incident, highest priority first (BR-GOV-04) |
| `POST /agents/{key}:pause` (body: scope, reason) | Admin, Operator, OnCall, SecOps | Scope: global, product or environment (BR-AGT-03). Detection continues |
| `POST /agents/{key}:resume` (body: scope, reason) | Admin; fresh sign-in | Signals incidents held by that pause. A second Admin comes in P3 |

- **Recording a change.** Each change writes the state and its ledger block in one transaction: `KILLSWITCH_ACTIVATED`, `KILLSWITCH_RELEASED`, `AGENT_PAUSED` or `AGENT_RESUMED`.
- **The P1 CLI.** It stays for break-glass use.

---

## 10. Decision gate changes (E2)

| Check | P1 | P2 |
|---|---|---|
| 6 limit or window | NEEDS_APPROVAL | NEEDS_APPROVAL **unless approved** |
| 7 Supervised and Auto | NEEDS_APPROVAL | NEEDS_APPROVAL **unless approved** |
| 8 Approve tier | NEEDS_APPROVAL unless approved | Unchanged |
| 5 not allowed | NEEDS_APPROVAL | Unchanged; an approval never overrides it |

Other changes:
- **Input.** `approval` gains an optional `id`, recorded with the decision. Schema version 1 still applies, because the field is optional.
- **Version.** `policies/aegis/meta.rego` becomes `2026.10.2`.
- **Oracle.** `policies/tools/generate_matrix.py` is updated **by someone other than the policy author**, as in P1, and the matrix regenerated. The approval dimension now matters for checks 6 and 7.

---

## 11. API changes

| Method and path | Who | |
|---|---|---|
| `GET /auth/config` | Public | New: mock or Entra, for the sign-in screen |
| `GET /auth/login`, `/auth/callback`, `/auth/step-up`; `POST /auth/logout`; `GET /auth/me`, `/auth/session` | — | Section 6 |
| `POST /auth/dev-login`, `/auth/dev-step-up` | Mock mode only | Mock sign-in on the session layer |
| `GET /approvals`, `/approvals/{id}`; `POST /approvals/{id}:approve`, `:reject` | Section 7 | New |
| `POST /killswitch:activate`, `:release` | Section 9 | New |
| `POST /agents/{key}:pause`, `:resume`; `GET /agents/{key}/controls` | Section 9 | New |
| `GET /incidents/{id}/actions`, `/incidents/{id}/approvals` | All viewers | New: action runs and approvals for the incident |
| `POST /incidents/{id}:close` | Admin, Operator | Now refused with 409 `ACTION_IN_PROGRESS` while the action runs; cancels a pending approval |
| `GET /.well-known/jwks.json` | Public | New: the key products verify tokens with |

**Breaking change for anything outside the console.** In Entra mode the API accepts only the session cookie, with `X-CSRF-Token` on changes. Bearer tokens remain in mock mode only.

---

## 12. Console changes

- **Sign-in.** The cookie session replaces the stored token. The console shows a warning 2 minutes before the idle timeout and a "Confirm it's you" prompt on `STEP_UP_REQUIRED`. The role picker and an email field stay in mock mode only, so two people can be played on one laptop.
- **Pending approvals** (`/approvals`) shows, for each request:
  - the incident, environment, action and entity;
  - the exact preview and the precondition result;
  - when it was requested and when it escalates or expires.

  Approve and reject each need a reason. A count of pending approvals appears in the header.
- **Incident detail** gains an approval panel, the action run (status, product execution id, result), and new timeline entries. States read Awaiting approval, Executing, Resolved and Failed.
- **Governance** (`/governance`, BR-GOV-01):
  - the kill switch, with confirmation and reason;
  - pause and resume for the remediation agent by scope;
  - each environment's mode, read-only (changing it is P4).
- **Header.** The kill switch can be turned on from every screen, after confirming (BR-GOV-01, BR-GOV-02).
- **Hidden controls.** Each button shows only for the roles in decision E7. The API enforces the same rules.

---

## 13. Cross-cutting work

### 13.1 Configuration (`.env`)

```dotenv
REDIS_HOST=redis
REDIS_PORT=6379
REDIS_PASSWORD=<random>
REDIS_DB=0
REDIS_TIMEOUT_MS=2000
REDIS_HOST_PORT=6380
SESSION_SECRET=<32+ random characters>
SESSION_COOKIE_SECURE=true
SESSION_IDLE_MINUTES=30
SESSION_ABSOLUTE_HOURS=12
STEP_UP_MINUTES=15
ENTRA_TENANT_ID=
ENTRA_CLIENT_ID=
ENTRA_CLIENT_SECRET=
ENTRA_REDIRECT_URI=
ENTRA_ROLE_GROUPS={}
ACTION_SIGNING_KEY_FILE=/run/secrets/aegis/action-signing.pem
ACTION_SIGNING_KEY_ID=aegis-local-1
ACTION_ENDPOINTS={"RITESYNC/LOCAL_STACK": "http://ritesync-actions-mock:9098"}
ACTION_HTTP_TIMEOUT_MS=5000
ACTION_MAX_RUNTIME_SECONDS=600
APPROVAL_ESCALATE_HOURS=4
APPROVAL_EXPIRE_HOURS=24
AEGIS_JWKS_URL=http://backend:8000/.well-known/jwks.json
```

The signing key file lives under a git-ignored `.secrets/` folder, created by `make signing-key`, and is mounted read-only into the backend and worker. `AEGIS_JWKS_URL` is read by the mock endpoint only.

### 13.2 Audit events added

- **Approvals:** `APPROVAL_REQUESTED`, `ACTION_APPROVED`, `ACTION_REJECTED`, `APPROVAL_ESCALATED`, `APPROVAL_EXPIRED`, `APPROVAL_CANCELLED`.
- **Incidents:** `INCIDENT_RESOLVED`.
- **Actions:** `ACTION_REFUSED`, `ACTION_PRECONDITION_FAILED`, `ACTION_EXECUTED`, `ACTION_VERIFIED`, `ACTION_FAILED`.
- **Governance:** `KILLSWITCH_ACTIVATED`, `KILLSWITCH_RELEASED` (replacing P1's `KILLSWITCH_CHANGED`), `AGENT_PAUSED`, `AGENT_RESUMED`, `ENVIRONMENT_MODE_CHANGED`.
- **Sign-in:** `AUTH_STEP_UP`, `AUTH_SESSION_EXPIRED`.

### 13.3 Metrics added

| Metric | Labels |
|---|---|
| `aegis_approval_to_call_seconds` | Histogram; target 95% under 10 s |
| `aegis_approvals_total` | `result` |
| `aegis_actions_total` | `action`, `result` |
| `aegis_action_refusals_total` | `reason` |
| `aegis_killswitch_refusals_total` | |

### 13.4 Security

- **Logs.** Action tokens are never logged. Product `detail` is redacted before it is stored.
- **Contract.** The executor's client is the only code that calls `/aegis/actions/*`. A test replaces the P1 "no product client" guard with "only `executor/` calls products".

### 13.5 Runbook additions

- an action stuck as Executing;
- the product endpoint is down;
- the kill switch was turned on during a call;
- the signing key is missing;
- an approval is stuck pending.

---

## 14. Testing and CI

| Level | Covers |
|---|---|
| Policy | The regenerated matrix with approvals for checks 6–7; 100% coverage |
| Workflow (Core test server) | Approve then run then verify; reject; expire at 24 h and escalate at 4 h (time-skipping); kill switch on between approval and call; precondition fails at execution; product says failed; time limit passes; second decision refused (first wins) |
| Executor (PostgreSQL) | Runs against the mock app **in process** through httpx's ASGI transport, so tests exercise the real contract behaviour: idempotent retry, replay refused, entity lock, refusal paths |
| Sessions (PostgreSQL) | Idle and absolute expiry, sliding idle expiry, CSRF required, step-up, revocation, mock and bearer paths |
| Kill-switch timing | Flip the switch, then start an execution: refused, with the time from flip to refusal recorded (under 2 s) |
| End to end | The section 1 demo, by hand at sprint review |

**CI.** The `ci.yml` jobs gain the new tests. The mock's tests now check signatures with a test key pair.

---

## 15. Stories and sprint plan

| Story | Builds | Depends on |
|---|---|---|
| **S1 Session layer** | Sessions in Redis; cookie, CSRF, timeouts, step-up; mock sign-in on sessions; roles OnCall and SecOps; console sign-in and expiry warning | — |
| **S2 Entra sign-in** | OIDC code + PKCE, group-to-role mapping, step-up with `max_age=0`. Tested against Entra once registered | S1, Entra registration |
| **S3 Approvals** | `approvals`; `ApprovalWorkflow`; API; policy change E2; incident states and outcomes | S1 |
| **S4 Executor** | `action_runs`; `ActionWorkflow`; signer and JWKS; product client; last check, precondition, call, poll, verify; mock signature check | S3 |
| **S5 Governance** | Kill-switch and pause APIs; Governance page; header kill switch; release signals in priority order; timing test | S1 |
| **S6 Console** | Pending approvals, approval panel, action runs, new states | S3, S4 |
| **S7 Supervised LOCAL_STACK and demo** | `set-mode` CLI (Safe Mode only), flag `remediation.execute`, pack `action_parameters`, runbook, demo script | S4 |
| **S8 Line up P3** | Default autonomy limits per agent and the change-freeze calendar source, agreed with Admins; vault choice and its signer | — |

| Track | S6, weeks 1–2 | S7, weeks 3–4 |
|---|---|---|
| Platform | S1 | S2 (if the registration exists), S7 |
| Policy and workflow | S3 | S4 |
| Executor | Signer, product client, mock signatures | S4 finish, timing test |
| Console | S6 against mocked responses; Governance (S5) | S6 against the real API |
| Integration | S8 line-ups | Demo, runbook |

**If the sprints run tight**, cut in this order:
1. Story S2: Entra waits for its registration anyway, and mock sign-in covers the demo.
2. The Governance page: the kill switch stays in the header, and pause is available through the API.
3. Escalation timers: keep expiry.

---

## 16. Lines up for P3

| Item | Who | Needed by |
|---|---|---|
| Default autonomy limits per agent: actions per hour, entities per action | Admins | End of P2 |
| Change-freeze calendar source | Admins and Platform | End of P2 |
| Vault choice (HashiCorp or OCI) and the signing key in it | Platform and Security | Before staging |
| A01 implemented in RiteSync's test environment, and A04 defined | RiteSync team | Staging rollout of P2 |

---

## 17. Risks

| Risk | Mitigation |
|---|---|
| Entra registration is late | Mock sign-in on the same session layer (E4); S2 is the first cut |
| RiteSync's A01 isn't ready | The mock implements the contract; staging waits for RiteSync |
| An action runs twice | Idempotency key per attempt; the product honours it; a unique index on action runs; tests replay the call |
| The kill switch misses a call already accepted by the product | Read live in the same step as the call (E12). The runbook covers recalling it on the product side |
| Executing in an environment by mistake | Three locks: the environment must be Supervised (only Safe Mode environments can be switched in P2), flag `remediation.execute` must be on, and the gate must say RUN on its last check |
| Cookie rules on plain-http localhost | `__Host-` cookies need Secure, which browsers allow on localhost. Covered by a console test; documented for the Vite dev server |

---

## 18. Needs input

| Question | Who | Needed by |
|---|---|---|
| ~~Sign-off on E1–E7~~ | Product owner | Done, 12 Oct 2026 |
| A01 precondition, verification and rollback; what A04 is | RiteSync team | Middle of S6 |
| Entra app registration (redirect URI, group claims) and the groups that map to each role | Identity team | Start of S7 |
| Which vault (HashiCorp or OCI) | Platform and Security | End of P2 |

---

## 19. Choices made while building

Each is also in the decision log.

| Choice | Why |
|---|---|
| Decisions reach `approval:<id>` as a signal; the API reads the approval to learn who won (200, 409, or 202 while recording) | Core's time-skipping test server, the approved local test tool, can't be relied on for updates. The workflow stays the only writer, so the first decision still wins |
| Whoever raised an injected incident is barred from approving it, as well as the requester | In P2 the agent requests every action, so this is what makes "no self-approval" mean something: one person can't inject a fault and approve its fix |
| A precondition failing at the last check sends the incident back to Open; it is re-evaluated after a minute with a new approval | Simpler and safer than re-opening the same approval, which the approver agreed to under a precondition that no longer holds |
| An incident can't be closed while its action runs (409 `ACTION_IN_PROGRESS`); closing during an approval cancels it | A call can't be recalled; a pending approval can |
| A retry that finds a call may have reached the product, but the gate now refuses, fails the action for people instead of calling again | Never call after the kill switch, and never risk a second run |
| While an action is in flight, the incident's quiet-window close is suspended; a failed action waits for people | An approval can wait up to 24 hours, far past F01's 15-minute quiet window |
| `SESSION_SECRET` and `SESSION_COOKIE_SECURE` join the settings; polling carries `X-Aegis-Background: 1` | All configuration comes from `.env`; BR-AUTH-05's idle timeout is about the person, not the browser polling |
| The signing key is created by a one-off `keygen` compose service (`make signing-key`) and read at every use | No restart after creating it; the file is readable only by the backend's user |
| Sessions moved from PostgreSQL to Redis (E3, revised 13 Oct), a seventh container: `redis:7.2.6-alpine`, kept on disk, never evicting | The product owner's choice, so ended sessions delete themselves. 7.2 is the last BSD-licensed Redis; tests use an in-memory stand-in locally and a real Redis in CI |

---

## Appendix: traceability

| Requirement | Story |
|---|---|
| BR-AUTH-05 (timeouts), BR-AUTH-06 (fresh sign-in), BR-AUTH-07/08; TRD §16.1, §12.1 | S1, S2 |
| BR-APR-01–06, BRD §6.5; TRD §6.3 (`ApprovalWorkflow`), §15.2 | S3, S6 |
| BRD §6.3 (execution rules), BR-APR-04/05; TRD §6.3 (`ActionWorkflow`), §6.4 (second check), §6.9 (idempotency), §15.5, §16.4; Architecture §4.6 (entity lock) | S4 |
| BR-GOV-01–04, BR-AGT-03/04; TRD §18.2 (kill switch under 2 s) | S5 |
| BRD §6.1 (Supervised), BR-APP-13, BR-GOV-05 (mode change, full workflow in P4) | S7 |
