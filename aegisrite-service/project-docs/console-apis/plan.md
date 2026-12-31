# Console APIs: plan

Branch `feature/console-apis`, cut from `phase-3-detection` at 25cf91f. The new web console in aegisrite-web
(prototype: `aegisrite-web/prototype/aegis-console-prototype.html`) shows pages that this backend cannot serve yet. This plan adds
the APIs behind them. Status: **approved 2026-10-17, being built story by story.**

User's answers (17 Oct):
- **Authentication:** clients sign in to Aegis itself (RiteChat does not do it for them), so Aegis's own Microsoft sign-in has to
  be fully set up; sessions stay in Redis (C1, C-01).
- **AI Models:** editable in the console, providers and keys included (C8, C-06).
- **Ask Aegis:** streamed (C9, C-09).
- **Security:** not in this branch. There is no detection list yet, and the console shows no invented findings (Q2).
- Commits: `Phase 3: C-NN …`.

## What exists, and what each page needs

| Page | Exists today | Missing |
|---|---|---|
| Sign-in profile | Redis session (`services/sessions.py`), Entra code flow (`services/oidc.py`) | The person's photo and directory details |
| System Map | Open incidents, `aegis_signal_source_up` gauge (signals process only), agent heartbeats | A per-product topology, and a status per component |
| System Health · log stream | Lines in Kafka `signals.norm.<p>` (7 days); at most 20 per candidate in `detection_candidates` | A queryable store of recent redacted lines |
| System Health · patterns | `log_templates` (warn/error/fatal only, cumulative `count`), `signal_baselines` | Counts per window, to say "up" against normal |
| System Health · freshness | `freshness.yaml` with `tables: []`; last-load times in memory only | Configured tables, and last loads written to Postgres |
| System Health · services | Nothing probes RiteSync | Source status written to Postgres; probes later |
| System Health · commentary | The LLM gateway | A commentary job, prompt and table |
| Shift Reports | The LLM gateway | A report job, prompt and table |
| AI Models | One model for every task (`ModelSettings`) | Model per task (G17) |
| Ask Aegis | Per-incident chat (`solution/chat.py`, tools need an incident) | A system-wide conversation with its own tools |
| Demo Controls | F01 by API; `signals.replay` cases f01 and unknown-anomaly | A scenario list and trigger for every catalog fault with a `detection` block |
| Security | Nothing | A whole feature (see Q2) |

## Decisions (C1 to C12)

- **C1 · Profile in the Redis session.** In the Entra callback the backend also asks Graph (`/me`, `/me/manager`,
  `/me/photo/$value`) with the access token from the code exchange (scope `User.Read`). It stores the profile in the session
  record and the photo in Redis next to it, with the same lifetime and at most 100 kB. The token is not kept. Graph failing never
  fails sign-in: the profile is just missing. New routes: `GET /api/v1/auth/profile` and `GET /api/v1/auth/photo` (404 when none).
  Mock sign-in has no profile.
- **C2 · Recent lines in Postgres.** The signals service writes every normalised line to a new table `signal_lines` (ULID id,
  product, environment, component, level, time, entity, request_id, text ≤4000). It is pruned to `SIGNAL_LINES_RETENTION_HOURS`
  (24) by the existing flush task. Lines are already redacted before they reach it. Reading Kafka or Loki from the API was rejected:
  it means a consumer per request or redacting a second time.
- **C3 · Pattern counts per hour.**
  - The template miner also writes `log_template_counts`: template, UTC hour, count. The count only ever goes up. Rows are kept 8
    days.
  - Each template seen in the last 24 hours gets a status:
    - **New:** first seen within `NEW_ERROR_LOOKBACK_HOURS`.
    - **Up:** the last 24 hours ≥ `RATE_SPIKE_FACTOR` × its normal day, the mean of the 6 days before.
    - **Same:** otherwise, and always when there's no history to compare with.
  - "Known (matches a rule)" was dropped: a template can't be matched to a rule reliably.
- **C4 · Freshness persisted.** Freshness last loads go to a table `table_freshness` (product, env, entity, last_load_at,
  every_minutes, grace_minutes). The RiteSync tables in `freshness.yaml` are still empty (D1), so the page says "No tables
  configured" until they are filled.
- **C5 · Source status persisted.** The signals service writes each source's state to `signal_sources` (state, last line at,
  last error) every status tick, so the API can read it. Probing RiteSync directly (HTTP or TCP) is out of scope here.
- **C6 · Topology per product in its pack.** `packs/<product>/topology.yaml` lists components (id, name, kind, cluster, x, y,
  role, the log `component` names and rule ids that belong to it) and links. Status: Down when a Critical incident or a silence or
  freshness candidate is open on it; Degraded for any other open incident or a stale source; Not monitored when no log component
  maps to it; otherwise Connected. Aegis's own components come from agent heartbeats.
- **C7 · Commentary and shift reports are Temporal jobs.** They run on the `aegis.system` queue through the gateway, with prompts
  `prompts/health/commentary.md` and `prompts/reports/shift.md`. Their input is counts, open incidents, patterns and freshness,
  never raw lines beyond the evidence already shown. Commentary runs on a schedule every `COMMENTARY_EVERY_MINUTES` per
  environment; reports run on demand (Admin, Operator) and on a schedule every `SHIFT_REPORT_EVERY_HOURS`. They are stored in
  `health_commentary` and `shift_reports`. When the model is unavailable they say so; there is no made-up text.
- **C8 · Models are edited in the console (the database half of G17).**
  - Tables: `ai_providers` (id, kind openai_compatible, name, base_url https only, key encrypted, key_hint, external,
    egress_acknowledged_by/at, enabled) and `ai_routes` (task group → provider and model).
  - Keys are encrypted with Fernet. The encryption key is read from the file named by `AI_KEYS_SECRET_FILE`, from `.env`. Keys are
    never returned, logged or audited; only their last four characters are shown.
  - The `.env` model (`LLM_*`) stays as the built-in provider "Default (from .env)". A group with no route, or whose provider is
    off, has no key, or is external and not acknowledged, uses it and says why.
  - `ModelSettings.model(task)` resolves the route. The `SETTINGS_SOURCE` switch G17 reserved becomes `env | database`.
  - Only Admins edit, with a recent sign-in. Every change is audited (without the key).
  - A test call (`POST /ai/providers/{id}:test`) sends one fixed prompt with no data in it.
- **C9 · Ask Aegis is streamed.**
  - `POST /api/v1/ask/stream` answers `application/x-ndjson`, one event per line: `status`, `tool` (name and arguments), `result`
    (a short summary), `answer` (text, tools used), `error`.
  - The turn runs in the API process under `ASK_TURN_SECONDS`, with at most `ASK_MAX_TOOL_STEPS` steps and one turn per person at a
    time (a Redis lock). Temporal is not used because it can't stream.
  - Read-only tools: open_incidents, pending_approvals, incident_detail, table_freshness, log_patterns, recent_lines (bounded) and
    search_knowledge.
  - Text is redacted and audited by digest, as in G36. Messages are stored in `ask_conversations` and `ask_messages`, per person.
    `GET /api/v1/ask/{conversation_id}` returns the history (owner only).
  - The web console's nginx already turns off buffering for `/api/`.
- **C10 · Demo scenarios from the catalog.** `GET /api/v1/demo/scenarios?product=` lists every enabled rule with a `detection`
  block, plus U01 (unknown anomaly). `POST /api/v1/demo/scenarios/{rule}:trigger` (Admin only; Safe Mode environments only)
  builds one log line per fault from `tests/test_document_rules.py`'s real error lines, moved to `backend/app/scenarios/lines.py`.
  It replays them through `signals.raw` with `injected=true`, so detection is exercised end to end. It is not posted as a
  finished detection.
- **C11 · New permissions.** Read routes: any signed-in role. Generating a report: Admin and Operator. Triggering a scenario:
  Admin only (the user's call on 18-Oct, over BR-SBX-06's Admin and Operator). In production the demo routes answer 404
  `DEMO_OFF` and the console hides Demo Controls (the user's call, 18-Oct). Ask Aegis: any signed-in role.
- **C12 · Each page appears only when its API answers.** The web console hides a page whose route returns 404, so this branch
  and the web app can ship separately.
- **C14 · Nothing is set up in advance (the user's call, 18-Oct).** An Admin registers each application, which loads its
  pack, creates its environments, sets up the AI models and allows each application's actions under Governance.
  Migration 0039 removes what earlier migrations seeded for the proof of concept, where it was never used: RiteSync with
  its three environments, its allow-list and flags. It also removes the stand-in model. The test suite registers RiteSync
  itself (`tests/seed.py`). The worker restarts itself when the registered applications change.
- **C13 · Security, from what Aegis already reads (story S-01; the user's answers, 18-Oct).** Every SECURITY_SWEEP_MINUTES
  a sweep on `aegis.system` checks each environment:
  - **Secrets in logs:** the masker's tokens in the kept lines, read from a cursor.
  - **Failed sign-ins:** SECURITY_SIGN_IN_FAILURES from one component in one check.
  - **Database accounts that can write:** checked from the catalogue by the signals service with each database box's probe,
    because that service is the one that reaches the databases. The sweep reads the result from the probe row.
  - **Risky map settings:** logs read without authentication, a bus or mail without encryption, plain http.

  One open finding per environment, check and subject, updated when seen again. A finding **only informs**: nothing is held.
  **Every role decides** (assign, note, escalate one severity up, close, reopen) until RBAC permissions replace the role lists
  (`app.security.decisions.may_decide`). Each finding and decision is audited. Audit-based checks per application (watermark
  moved without a run, an account used from a new host) come later, from each pack.

## API

| Method and path | Who | Returns |
|---|---|---|
| GET `/api/v1/auth/profile` | signed in | `{name, email, job_title, department, office_location, city, country, company, manager:{name,email}\|null, has_photo}` or 404 |
| GET `/api/v1/auth/photo` | signed in | image, or 404 |
| GET `/api/v1/system/map?product&environment` | signed in | `{components:[{id,name,kind,cluster,x,y,role,status,reasons[],incident_ids[]}], links:[{a,b,label,status}], checked_at}` |
| GET `/api/v1/health/logs?product&environment&after_id&component&level&q&limit` | signed in | `{lines:[{id,time,level,component,entity,request_id,text}], next_after_id}` |
| GET `/api/v1/health/patterns?product&environment` | signed in | `[{template_id,component,level,template,status,last_hour,normal,first_seen,last_seen}]` |
| GET `/api/v1/health/freshness?product&environment` | signed in | `{configured:bool, tables:[{entity,status,last_load_at,every_minutes,late_minutes}]}` |
| GET `/api/v1/health/services?product&environment` | signed in | `[{name,kind,state,detail,checked_at}]`: sources, Aegis's containers' agents |
| GET `/api/v1/health/commentary?product&environment` | signed in | latest `{window_start,window_end,status,summary,observations[],watching_next,model,created_at}` or 404 |
| GET `/api/v1/reports?product&limit` | signed in | `[{id,environment,period_start,period_end,summary,action_items[],counts,model,created_at,created_by}]` |
| POST `/api/v1/reports:generate` (202) | Admin, Operator | `{product,environment,hours}` → `{workflow_id}` |
| GET `/api/v1/ai/models` | signed in | `{providers:[…], routes:[{group,tasks[],provider_id,model,effective:{provider,model,fallback_reason}}], usage_24h}` (no keys) |
| POST `/api/v1/ai/providers` | Admin, fresh | `{name, base_url, api_key?}` → provider |
| PATCH `/api/v1/ai/providers/{id}` | Admin, fresh | `{name?, base_url?, api_key?, clear_key?, enabled?, egress_acknowledged?, reason}` → provider |
| DELETE `/api/v1/ai/providers/{id}` | Admin, fresh | `{reason}`; routes using it fall back |
| POST `/api/v1/ai/providers/{id}:test` | Admin | `{model}` → `{ok, latency_ms, detail}` |
| GET `/api/v1/ai/providers/{id}/models` | Admin | the provider's own model list |
| PUT `/api/v1/ai/routes/{group}` | Admin, fresh | `{provider_id, model, reason}`; DELETE puts it back on the default |
| POST `/api/v1/ask/stream` | signed in; `map_setup` Admins | `{conversation_id?, product, environment, question, mode?: operate\|map_setup}` → NDJSON events; a map_setup answer adds `proposals[]` and `notes[]` |
| GET `/api/v1/ask?product&mode` | signed in | your conversations, `mode` included |
| GET `/api/v1/ask/{conversation_id}` | the owner | `{mode, messages:[{seq,role,text,tools[],proposals[],created_at}]}` |
| POST `/api/v1/ask/{id}/messages/{seq}/proposals/{n}:apply` | the owner, Admin | applies the proposal to the map's draft (starting one), once → the draft; 409 `PROPOSAL_APPLIED`, `PROPOSAL_STALE` (story C-11) |
| GET `/api/v1/demo/scenarios?product` | signed in | `[{rule,title,component,tier,priority,entity,safe_environments[]}]` |
| POST `/api/v1/demo/scenarios/{rule}:trigger` (202) | Admin | `{product,environment}` → `{lines_sent, environment}`; 422 `NOT_SAFE_MODE` |
| PUT `/api/v1/products/{product}/allow-list` | Admin, fresh | `{actions: [code], reason}` → `{product, actions}`; the remediation agent may propose and run only these; 409 `ALLOW_LIST_UNCHANGED`, 422 `UNKNOWN_ACTIONS` |
| POST `/api/v1/products` (201) | Admin, fresh | `{key, name, reason}` → the product with its Safe Mode replay environment; an empty allow-list; 409 `PRODUCT_EXISTS`, 422 `PRODUCT_NOT_REGISTERED` (story 34, from the console) |
| GET `/api/v1/security/findings?product&environment&state=open\|closed\|all&limit` | signed in | `[{id,environment,detection,subject,severity,title,verdict,facts[],status,assignee,escalated,occurrences,first_seen,last_seen,closed_*}]`, open and most severe first (story S-01) |
| GET `/api/v1/security/findings/{id}` | signed in | the finding with `events[]` |
| POST `/api/v1/security/findings/{id}:decide` | every role, until RBAC | `{action: assign\|note\|escalate\|close\|reopen, text?}` → the finding; 409 `FINDING_CLOSED`, `FINDING_OPEN`, `FINDING_OPEN_AGAIN`; 422 `TEXT_REQUIRED` |
| GET `/api/v1/security/coverage?product` | signed in | `[{environment,detection,name,description,state: running\|no_source\|not_checked\|failed\|pending,detail,checked_at}]` |
| GET `/api/v1/security/activity?product&limit` | signed in | `[{finding_id,environment,title,severity,kind,actor,text,at}]`, newest first |
| PATCH `/api/v1/products/{product}/environments/{environment}` | Admin, fresh | `{mode?, fixes_to?: mock\|product, reason}` → the product with its environments (`mode`, `safe_mode`, `mock_actions`, `fixes_to`); 409 `NO_PRODUCT_ENDPOINT`, `SAFE_MODE_USES_THE_MOCK`, `AUTONOMOUS_NEEDS_THE_PRODUCT`, `ENVIRONMENT_UNCHANGED` (story M-11) |

Errors use the existing envelope and codes; reads are bounded (`limit` ≤ 500).

## Stories, in build order

| # | Story | Migration | Tests |
|---|---|---|---|
| C-01 | Authentication setup: profile and photo in the Redis session (C1); a guide to the Entra app registration (redirect URI, groups to roles, Graph `User.Read`) and the settings | none | callback with a fake Graph; Graph down; mock sign-in |
| C-02 | `signal_lines` written and pruned; GET /health/logs (C2) | 0028 | after_id paging, filters, retention |
| C-03 | Hourly template counts; GET /health/patterns (C3) | 0029 | New/Up/Known/Same |
| C-04 | Freshness and source state persisted; GET /health/freshness, /health/services (C4, C5) | 0030 | not configured; late; source down |
| C-05 | `topology.yaml` for RiteSync; GET /system/map (C6) | none | status rules |
| C-06 | Models edited in the console: providers, encrypted keys, routes, test call (C8) | 0028b | routing and fallback reasons; key never returned; Admin + fresh; egress acknowledgement |
| C-07 | **Done.** Commentary job (Solution agent's model, decided 18 Oct), prompt, schedule; GET /health/commentary (C7) | 0035 | stub model; model down; paused |
| C-08 | **Done.** Shift report job, prompt; GET /reports, POST /reports:generate (C7) | 0035 | stub model; roles |
| C-09 | **Done.** Ask Aegis, streamed: read-only tools, prompt, tables, NDJSON route; the Solution agent's model (C9) | 0036 | stream events with a stub model; owner only; one turn at a time; paused agent |
| C-11 | **Done.** Ask Aegis helps an Admin set up the map (`mode: map_setup`): read-only map tools (types, the draft or saved map, save blockers, unplaced log names), prompt `ask/map_setup`, proposals made concrete and checked as a map document before they are shown (secrets and unknown settings left out), applied by the Admin to the draft only | 0037 | proposals: concrete, secrets dropped, stale refused; Admins only; applied once, audited |
| C-10 | **Done.** Demo scenarios from each pack's `scenarios.yaml` (real log lines, or a recorded case); list, trigger through `signals.raw` as the replay environment (C10) | none | Safe Mode only; roles |
| S-01 | **Done.** Security from what Aegis reads (C13): the four checks, the sweep and its schedule, the database write check with the probe, findings, decisions, coverage, activity | 0038 | each check; write check once per interval; sweep opens once and keeps coverage; decisions, reopen refused beside a newer one |

Each story ends with `ruff check`, `mypy app` and the unit tests run locally; database tests run in CI. New tables are added to
`TABLES_EMPTIED_PER_TEST`. New settings go in `Settings` and `.env.example` with no defaults. Commits start with `Phase 3:` and the
story id, unless you name another phase.

## Not in this plan

- **Security from each application's audit and access logs:** the prototype's examples (a watermark moved without a run, an
  account used from a new host, masking turned off). These need each pack to name its audit sources.
- Telling people outside the console about a finding: notifications arrive with Teams and email.
- Probing RiteSync services over HTTP or TCP.
