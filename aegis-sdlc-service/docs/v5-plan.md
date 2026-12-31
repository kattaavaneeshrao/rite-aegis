# SDLC service: v5 flow plan

Source of truth: `Aegis-SDLC-Coding-Flow-v5.pdf` (11 Nov 2026). Branch `feature/v5-flow` in SDLC-Service and SDLC---PublicAPI;
`feature/sdlc-v5` in aegisrite-service / aegisrite-web. Nothing is pushed until the owner says so.

## 1. Target lifecycle (SDLC service)

Steps: 1 Checks (Public API) -> 2 Pre QA -> 3 Planner -> 4 Coding agent -> 5 Dev QA -> 6 Security scan -> 7 Code reviewer
-> 8 PR agent -> 9 a person merges on GitHub -> 10 Deployment checker -> 11 Post QA -> (Aegis) 12 Oversight 7-day watch.

| Status | Stage (agent) | Input | Decision |
|---|---|---|---|
| ACCEPTED | - | admitted | queue PRE_QA (was PLANNING) |
| PRE_QA | pre_qa (Pre QA) | `Reproduced(kind="code")` | queue PLANNING; update reproducible=True, summary `pre_qa` |
| PRE_QA | | `Reproduced(kind="environment")` | status ENVIRONMENT_ISSUE; event `environment_issue` {summary, suggested_fix, evidence} |
| PRE_QA | | `NotReproduced` | status NOT_REPRODUCIBLE (terminal); update reproducible=False, not_reproducible_reason; event `not_reproducible` {reason} |
| PLANNING | planner | `PlanReady` | queue CODING; round = max(state.round, 1); summary plan (no reproducible branching any more) |
| CODING | coder (Coding agent) | `ChangeReady` | queue TESTING (unchanged) |
| TESTING | tester (Dev QA) | unchanged | unchanged |
| SCANNING | scanner (Security scan) | unchanged | unchanged |
| REVIEWING | reviewer (Code reviewer) | unchanged | unchanged |
| PR_OPEN / DONE | publisher (PR agent) | unchanged, except `PrMerged` | status MERGED **and queue DEPLOYING**; event `merged` (unchanged data) |
| DEPLOYING | deploy_checker (Deployment checker) | `Deployed(head_sha, evidence)` | queue POST_QA; event `deployed` {head_sha, evidence} |
| DEPLOYING | | `NotDeployed(reason)` | failure `deploy_not_confirmed` |
| POST_QA | post_qa (Post QA) | `Verified(evidence)` | status RESOLVED (terminal); event `resolved` {evidence, summary, error_signature, merge_sha, deployed_at, pr_url} |
| POST_QA | | `NotVerified(details)` | one retry (summary `post_qa_failures`), then failure `post_qa_retry_exhausted`. The retry queues PLANNING, round+1, event `post_qa_failed` {round, details}; at the round budget, failure `rounds_exhausted` |
| ENVIRONMENT_ISSUE | - | signal `EnvironmentResolved(by, note)` | status CLOSED; reason `environment_resolved`; event `closed` {reason, by} |

- New statuses: PRE_QA, ENVIRONMENT_ISSUE, NOT_REPRODUCIBLE, DEPLOYING, POST_QA, RESOLVED. `WRITING_TEST` and `Stage.QA` stay in
  the enums (old rows) but nothing moves into them any more.
- TERMINAL: REJECTED, NOT_REPRODUCIBLE, RESOLVED, CLOSED, FAILED, CANCELLED. **MERGED is no longer terminal.**
- ACTIVE (work slots): PRE_QA, PLANNING, CODING, TESTING, SCANNING, REVIEWING, POST_QA. DEPLOYING and ENVIRONMENT_ISSUE wait, hold no slot.
- New event types: `environment_issue`, `deployed`, `post_qa_failed`, `resolved`. New client action: POST
  `/v1/work-items/{id}/environment-resolved` {by, note} (only in ENVIRONMENT_ISSUE, else 409).
- New stages: `pre_qa`, `deploy_checker`, `post_qa`. The `qa` stage is removed from the registry.
- Cancel, NeedsInfo, Failed, StageError keep their current rules in every active status.

## 2. Agents (only the ones in the diagram)
Pre QA (model `sdlc_pre_qa`), Planner (`sdlc_planner`), Coding agent (`sdlc_coder`), Dev QA (no model), Security scan (no model),
Code reviewer (`sdlc_reviewer`, different model from the Coder), PR agent (template, no model), Deployment checker (no model),
Post QA (model `sdlc_post_qa`). The service's LLM client agent keys: add `sdlc_pre_qa`, `sdlc_post_qa`; `sdlc_qa` is retired.

## 3. Deployed-app testing (Pre QA, Post QA)
Per repository "app profile" (new columns on `repositories`): `app_url` (base URL), `app_version_url` (optional: a URL whose body
contains the deployed commit), `app_write_allowed` (bool, default false), `app_auth_env` (optional: name of an environment variable
holding an `Authorization` header value). Tool `app_request(method, path, headers?, body?)`: only the profile's scheme+host, no
redirect off-host, GET/HEAD only unless `app_write_allowed`, 10 s timeout, 64 KB body cap, response redacted before it reaches the
model. Pre QA also reads the knowledge base (past incidents, known environment problems) and the incident's evidence (work context).

### App down (Pre QA, Post QA, deployment checker)
Pre QA first probes the app of the item's environment: the version URL, `/`, `/health` and `/healthz`; any answer below 500 means
up. Unreachable, timeouts or 5xx on every path mean **app-down mode**, which never ends as NOT_REPRODUCIBLE. The deployed commit is
the one the version URL shows, else the last `Deployed` commit recorded for that repository and environment, else the base branch
head. That commit is started in the sandbox with the repository's preview profile (`repo set-preview`: `image`, `install`, `start`,
`url`, first `path` as the health page; no network beyond loopback). Same error class or stack frame file as Aegis's evidence:
`Reproduced(code)`, reproduced on `sandbox (app down)`, criteria "the app starts and answers its health check" plus the incident's
check. Starts fine: `Reproduced(environment)` (ENVIRONMENT_ISSUE) with evidence and likely causes read from the log lines. Cannot be
run (no profile, install fails, needs a database or a secret the sandbox lacks, crashes some other way, image refused): the model
maps the evidence onto the code, `reproduced_on` is `code (app down, not runnable)`, and it asks a person (NEEDS_INFO) when it cannot.
Aegis shows `reproduced_on` and the facts (`summary.pre_qa`, the `environment_issue` event). The deployment checker waits for the app to
answer again ("the deployed app is not answering yet") within the usual timeout; Post QA is `NotVerified` while the app is down.

## 4. Tests by the Coding agent
The Coding agent may ADD new test files (never edit or delete existing tests, CI or build files). Dev QA treats the test files the
change added as reproduction tests: they must FAIL on the base and PASS on the change (existing `compare` rule), else `TestsFailed`.

## 5. Deployment checker
After merge: CI/CD green on the merge commit (GitHub check runs / statuses of that SHA) AND the app verified on its URL: if
`app_version_url` is set, its body must contain the merge SHA (7+ chars); otherwise `app_url` must answer 2xx after CI is green.
Polls every 60 s up to `SDLC_DEPLOY_TIMEOUT_SECONDS` (default 3600), then `NotDeployed`.

## 6. Ledgers (both in the database, keyed by the Aegis incident key)
- Audit ledger = the existing hash-chained `step_log`, plus column `incident_key` (indexed; filled from the work item's
  `incident_id`; backfilled). Append-only, unchanged otherwise. No agent reads it during work.
- Sub ledger = new table `sub_ledger` (one row per incident_key): consolidated JSON (problem, attempts, per-stage outcome,
  pull request, deployment, post QA, final status, closure). Built only by the consolidation step from the Audit ledger + work
  items, after every committed decision. The Planner reads it when the same incident is attempted again.
- Closure: POST `/v1/incidents/{incident_key}/closure` {status: closed|reopened, by, note} appends an audit entry and updates the
  sub ledger status. Reads: GET `/v1/incidents/{incident_key}/audit-ledger` (paged), GET `/v1/incidents/{incident_key}/sub-ledger`.

## 7. Public API (SDLC---PublicAPI repo, package `sdlc_public_api`)
The only link. Aegis signs to the Public API (iss `aegis`, aud `public-api`); the Public API signs onward with its own key (iss
`public-api`). The SDLC service registers the Public API as its single client and sends its outbound calls (approval, work context,
model gateway, knowledge base, events) to the Public API, which forwards them to Aegis.
- Step 1 Checks on POST /v1/work-items: repository allowed (config allow-list per client), daily PR limit per repository
  (Redis counter, UTC day), second-person approval (calls Aegis approval check). Failure: 422 with the reason; no forward.
- Forwards: all `/v1/work-items*`, `/v1/events`, `/v1/incidents/*` (Aegis -> SDLC); events webhook, `/api/v1/sdlc/*`,
  `/api/v1/internal/llm/*`, knowledge-base search (SDLC -> Aegis). Publishes `/.well-known/jwks.json`, `/healthz`.

## 8. Aegis side (aegisrite-service, aegisrite-web)
SDLC base URL and trust = the Public API; handle the new events; environment issue shown with "Confirm resolved" (calls the
new action); "View on GitHub" instead of approve-before-merge; agent registry: `sdlc_qa` -> `sdlc_pre_qa`, add `sdlc_post_qa`;
Oversight 7-day watch: after `resolved` the incident stays open; after 7 days with no recurrence Oversight closes it, writes the
knowledge base and POSTs closure; a recurrence reopens it (closure status `reopened`, nothing added to the knowledge base).

## 9. Work packages (Haiku tasks; each ends with ruff, mypy --strict and its tests green)
| # | Repo | Task | Depends |
|---|---|---|---|
| S1 | SDLC-Service | domain enums, outcomes, machine transitions (section 1) + unit tests | - |
| S2 | SDLC-Service | migration 0007: status/next_status check constraints, repositories app profile columns, step_log.incident_key (+backfill), sub_ledger table | S1 |
| S3 | SDLC-Service | admit/intake: ACCEPTED queues PRE_QA; ACTIVE/TERMINAL sets used everywhere; environment-resolved client action + route + contract | S1 |
| S4 | SDLC-Service | `app_request` tool + app profile loading + CLI `repo set-app` | S2 |
| S5 | SDLC-Service | Pre QA stage + prompt + registry | S3, S4 |
| S6 | SDLC-Service | Planner: KB + Pre QA evidence + sub ledger input; drop reproducible decision | S5 |
| S7 | SDLC-Service | Coding agent may add tests (policy scope) + prompt; Dev QA RED/GREEN on added tests | S1 |
| S8 | SDLC-Service | Deployment checker stage | S2 |
| S9 | SDLC-Service | Post QA stage + prompt | S5 |
| S10 | SDLC-Service | ledgers: incident_key on step log, consolidation, sub ledger, closure + read routes, contract | S2 |
| S11 | SDLC-Service | event data schemas + contract for new events; remove `qa` from registry; README | S1-S10 |
| P1 | PublicAPI | gateway skeleton: settings, JWS in/out, JWKS, health, forwarder, tests | - |
| P2 | PublicAPI | step 1 Checks + Redis daily counter + tests | P1 |
| P3 | PublicAPI | Dockerfile, compose, README, contract sync | P2 |
| A1-A5 | aegisrite-* | section 8 | S11, P3 |

## 10. Follow-ups found in review
- Gateway: use the contract's error codes (`body_too_large`, `jwks_unavailable`) instead of `request_too_large` / `auth_unavailable`.
- Gateway: per-route body limit; `/api/v1/internal/llm/*` gets 4 MiB (setting `max_llm_body_bytes`), the rest keep 1 MiB.
- Planner `_vet_files` text fixed in S6; QA carried-test plumbing in `workspace/tools.py` is still wired from the registry (remove with the old QA stage).
- Done so far: S1 26fb5fa, S2 c7288c8, S3 9ec168c (+ its constraints moved to migration 0008_v5_stages_events), S7 abe132d - all merged into feature/v5-flow; full suite on the merge: 2052 passed, coverage 89%; P1a c9b0d66, P1b+P2 1f02ca6, P3 26246d6 (SDLC---PublicAPI feature/v5-flow).
- Done: S4 (app profile, `app_request`), S5, S8, S10, S9, S6, S11 merged (wave 2).

## 11. Next wave (in order)
S4 app profile + `app_request` tool (Haiku) -> S5 Pre QA stage (Sonnet) -> S6 Planner inputs (Haiku) ; S8 Deployment checker (Sonnet) ; S10 ledgers (Sonnet) ; then S9 Post QA (Sonnet), S11 cleanup/contract/README (Haiku), gateway follow-ups (Haiku), then Aegis A1-A5.
Open notes from S3: `ClosedData` needs the environment-closure shape, `FailedData` needs `deploy_not_confirmed`, LLM agent keys still `sdlc_qa` (S5/S9/S11).
- Gateway: replay-store outage code should be the contract's `store_unavailable` (G1 used `replay_check_unavailable`). G1 done: 6042e97 (64 tests).

## 12. Wave 2 done (11 Nov 2026)
S5 Pre QA, S8 Deployment checker, S10 ledgers, S9 Post QA (one retry), S6 Planner inputs (also for a new item of a reopened
incident), S11 event data/contract/README merged into feature/v5-flow; full suite in Linux with Postgres green (2197 tests,
coverage 89%). Gateway: `store_unavailable` code; contract synced to SDLC---PublicAPI. SDLC service side of v5 is complete.
Next: Aegis A1-A5 (section 8): Public API as SDLC base URL/trust; new events; "Confirm resolved"; "View on GitHub"; agent
keys sdlc_pre_qa/sdlc_post_qa; KB search endpoint `POST /api/v1/sdlc/knowledge-base/search`; Oversight 7-day watch (make the
7 days a setting). Then an end-to-end run on a real app (needs a test repo with app_url/version URL and a GitHub App).
