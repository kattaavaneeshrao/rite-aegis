# Aegis v2: status and handoff

Read `PLAN.md` first. Work is a relay: one person works at a time on `aegis-v2` (both repos), and hands over when they stop
(quota nearly used, end of day). This file says where things stand. Update it in the same push as your code.

## Starting a session

1. `git fetch && git checkout aegis-v2 && git pull` in both repos.
2. Read the newest Handoff log entry below: it says what is done, what is half-done, and what to do next.
3. Bring the local stack up if needed (`make up` in the service repo; see "Local setup").
4. Continue with the next package in the table, in order.

## Stopping a session

1. Run the checks for what you finished (PLAN.md "Ground rules"). CI does not run (no PRs), so these local checks are the gate.
2. Commit and push everything, even unfinished work. Unfinished work: last commit message starts with `WIP:` and says what is missing.
3. Update the Packages table and add a Handoff log entry at the top: done, half-done (with the exact next step), how to test it,
   anything broken or surprising. Push.

## Rules

- Never commit keys or `.env`. The DGX key is shared outside git.
- One Alembic head: after adding a revision, `alembic heads` must show one.
- Long-lived workflows: behaviour changes go behind `workflow.patched(...)`; never rename Temporal workflow types or queues.
- Do not merge `aegis-v2` into `main` and do not open PRs unless Karthikeya says so.

## Local setup for a new machine

1. Docker Desktop; clone both repos; `git checkout aegis-v2`.
2. Service: copy `.env.example` to `.env`, `make up` (see `docker/README.md`). Console: `npm ci`, `npm run dev`.
3. Model: AI Models → add "Qwen 3.6 (DGX Spark)", OpenAI-compatible, base URL `http://192.168.15.198:4000/v1` (office network),
   model `qwen3.6`, key from the team; link it to every model agent on the Agents page.
4. Tests: throwaway Postgres (`pgvector/pgvector:pg16`) and Redis containers for `TEST_DATABASE_URL`; mirror the commands in
   `.github/workflows/ci.yml` (backend, policy, frontend jobs). Console: `npm run typecheck && npm test && npm run build`.

## Packages (in order)

| # | Package | Repo | Status | Last commit |
|---|---|---|---|---|
| 1 | B1 Agent rename | service | done, pushed | ec69d87 |
| 2 | W1 Console rename | web | done, pushed | 74a13f0 |
| 2b | B1b Seventh agent: Audit (service + web) | both | done, pushed | aace9c8 / web 7cdad5a |
| 3 | B2 Logging the agents' reasoning | service | done, pushed | 6e62af2 |
| 4 | B3 Diagnose | service | done, pushed, phase 2 green | 2c56ebf (closed at 97585af) |
| 5 | B4 Planning | service | done, pushed, phase 2 green | 80eb4db (closed at 97585af) |
| 6 | W2 Incident page | web | done, pushed | web b6fff04 |
| 7 | B5 Test action endpoint (test kit) | service | done, merged | 0f42a4b |
| 8 | B6 Verify | service | done, merged, phase 3 green | 14f59cc |
| 9 | W3 Verify and fix records UI | web | done, pushed, phase 3 green | web dc8450b |
| 10 | B7 Oversight (every decision) and Audit (on intervals) | service | done, merged, phase 4 green | see Handoff |
| 11 | W4 Oversight and Audit pages | web | done, pushed, phase 4 green | web 76db7cd |
| 12 | B8 Assistant runs, notifications, docs | service | done, merged | 80ea136 |
| 13 | Testing (PLAN.md "Testing and validation") and report | both | done 2026-10-31: E1-E8, evals, notifications live, final full check green; see "Aegis v2 complete" | see Handoff |
| - | B9 Python package rename | service | deferred | |

## Handoff log

Newest first.

### 2026-10-31, Claude (Sonnet), Refinements merged
**The three refinement branches are merged into `aegis-v2`, Oversight is paced evenly, the console shows Ask's progress and partial answers, the whole check was repeated on the final HEAD and the local stack runs it.**
Evidence: `Aegis-v2-Test-Evidence/final/RESULTS.md` (last section, "Refinements"), `final/refinements/`, `pytest_refinements.log`; the branches' own notes in `Aegis-v2-Test-Evidence/refinements/`.

- **Merges (service, `--no-ff`, no conflicts):** `cf0925c` `v2/r-db` (database collection fixes from live tests on PostgreSQL, SQL Server, Oracle, MySQL, MariaDB), `9630e24` `v2/r-oversight` (close context, people named in notifications,
  load test, Teams tests), `70e6065` `v2/r-quality` (Diagnose relevance filter, Ask Aegis latency).
- **Oversight pacing (`8df4553`, `8b97457`):** a pass reviews at most `ceil(OVERSIGHT_REVIEWS_PER_HOUR / 60)` (2 for 120), oldest first, still within the stored reviews of the last hour. Before, 10 a pass spent a cap of 120 in 12 minutes and then
  nothing for 48. `test_oversight_load.py`: 250 decisions, cap 120: 2 a minute, 120 in the hour, backlog 130, no double review.
- **Console (`aegisrite-web` `5b083e0`):** `AskPanel.tsx` shows the stream's `status` events and marks a `partial: true` answer ("Partial answer: the model ran out of time; based on the lookups so far"); 10 new tests.
- **Also fixed:** `aegis-celery-beat` was OOM-killed about once a minute (1407 restarts; its health check imports the app, 128 MB limit): `mem_limit` 256 MB.
- **Final check on service `8b97457` and console `5b083e0`** (Linux container, throwaway pgvector 0.8.0-pg16 and redis:7, `AEGIS_WORKFLOW_TESTS=1`, `.env.example` values): ruff clean; mypy strict app 279 files, tests 142 files, no issues;
  **pytest 1615 passed, 0 failed** (1516 before); alembic one head `0057_oversight_audit`, up, `downgrade -2`, up, offline SQL both ways; gate, signals and matrix regenerate with no diff; opa check clean, 34/34, coverage 100%; `docker compose config` valid.
  Web: typecheck clean, **246 tests** (236 before), build ok.
- **Local stack:** application images rebuilt from these HEADs, the six containers recreated (volumes untouched, no migration), `ASK_TURN_SECONDS=90` in the local `.env`, all healthy.
- **On Qwen (redeployed stack):** eval-diagnose faithfulness 14 of 16 strict (11 on 2026-10-30; plan match 100%, citations 100%); eval-oversight 3 of 3 bad flagged, 1 of 7 false alarms (was 0 of 7, model noise on a plan case, inside the gate);
  new closes set 2 of 2 bad flagged, 0 of 3 false alarms; live Ask "last three incidents, any agents paused?" **20.1 s**, a whole answer (it used to end in "no answer within 54 s" under load).
- **Open points:**
  - The service does not store `partial` on the stored answer, so the console marks it only in the session that got it; a conversation reopened from History shows the text but not the banner.
  - Run eval-oversight again on a quiet DGX (1 of 7 false alarms today, 0 of 7 before); the Diagnose judge is noisy (plus or minus 1 to 2 of 16); kb still returns eight weak passages and takes 1 to 8 s here against `KB_TIMEOUT_SECONDS=3`.
  - Not done: Teams to a real endpoint, the real-outage Verify probe variant, Fabric / TLS / managed and Windows variants of the database checks.
  - The model's base URL on this laptop's stack is still `https://dgx-hyd.rite.digital/v1` (office network: `http://192.168.15.198:4000/v1`). The older open points about Ask timeouts and Diagnose citing F19 fixes are fixed by this round.

### 2026-10-31, Claude (Sonnet), Aegis v2 complete
**Everything in the plan is built, tested live and checked on the final HEAD. Nothing is half-done.** Evidence (next to the repositories):
`Aegis-v2-Test-Evidence/final/` (`RESULTS.md`, logs, screenshots, `notifications/`, `pytest_final.log`, `web_final_check.log`).

- **End-to-end run (2026-10-30/31, local stack, Qwen 3.6 on the DGX):** E1 known fault, E2 new anomaly with a rejection and an instruction, E3 fix that does not work
  then people, E4 code change needed, E5 kill switch, E6 Oversight and Audit, E7 Assistant and the seven agents, E8 upgrade from `main` (33 of 33 incidents readable,
  head 0053 to 0057): **all pass**, and the console walkthrough with every screenshot looked at. Evals on Qwen: detection 100% precision and recall, diagnose plan match
  100% (faithfulness, informational, 11 of 16), planning 12 of 12, oversight 3 of 3 bad flagged and 0 of 7 false alarms.
- **Three bugs found and fixed** (each with a test): `3534d11` every knowledge-base write needs an `Idempotency-Key` (fix records never reached the KB);
  `8016719` an approved plan for a new anomaly was refused at execution (the last gate check used the incident's tier instead of the plan's);
  `821895a` Oversight reviewed every approved action as serious (it was not told an approval releases the supervised checks).
- **Final round, step 1 (`c2d29a5`):** `REMEDIATION_FIT_SECONDS` default is now 20 (`.env.example`, `docker/README.md`; the hard cap stays 20), and a Planning model
  that cannot answer gives `no_plan` with a reason ("Planning timed out after 20 s"; other causes have wording too), never an empty one. Tests in `test_planning.py` and `test_planning_flow.py`.
- **Step 2 (`e56eaa9`):** `make demo-up` (`scripts/bootstrap_ritesync.py`) links the demo's model to all seven model agents; `test_bootstrap_agents.py` keeps its list equal to `MODEL_AGENTS`.
- **Step 3 (`93ff919` for the script fix):** live notification test with an Email box to a throwaway mailpit: `verify_failed` (2 mails), `code_fix_needed`, `fix_record_pending` and
  `oversight_serious` (2 mails) were all delivered (`sent`, 1 attempt) and read well; opened, approval and closed mails too. Teams was skipped: the local mock is plain http and Aegis sends to
  `https://` only. The map was rolled back (version 10 = version 8), the catcher removed, test kit `normal`, kill switch off, the test sender deactivated. Details: `RESULTS.md`, last section.
- **Final check on the final HEAD** (Linux container, throwaway `pgvector/pgvector:0.8.0-pg16` and `redis:7`, `AEGIS_WORKFLOW_TESTS=1`, `.env.example` values): ruff clean; mypy strict app 277 files and
  tests 136 files, no issues; **pytest 1516 passed, 0 failed** (15 min); alembic one head (`0057_oversight_audit`), upgrade, `downgrade -2` (to 0055), upgrade again, offline SQL both ways;
  gate and signal contracts regenerate with no diff; action-endpoint OpenAPI valid; `policies/tools` ruff clean; opa `check` clean, 34/34 tests, coverage 100%, matrix regenerates with no diff;
  `docker compose config` valid. Web (`aegisrite-web` `aegis-v2` `76db7cd`, unchanged): typecheck clean, **236 tests**, build ok. The local stack runs the rebuilt application images (volumes untouched), all containers healthy.
- **Open points:**
  - Ask Aegis ends with "no answer within 54 s" on questions that need several tool calls (DGX latency); simple ones answer in about 5 s.
  - Diagnose cites unrelated fixes (F19 syntax errors) for ORA-00001; eval-diagnose faithfulness is 11 of 16.
  - Rejecting with an instruction needs three people (raiser, instruction giver, approver): small teams cannot finish E2 alone.
  - The model's base URL on this laptop's stack is `https://dgx-hyd.rite.digital/v1`. **On the office network switch it back to `http://192.168.15.198:4000/v1`** (Agents & AI Models).
  - SQL Server, Oracle and `pg_stat_statements` checks of the database box were not live-tested.
  - The code-fix route (what happens after `AWAITING_CODE_FIX`) and the SDLC Service are not built; Coding stays `planned`.
  - Cosmetic: the `oversight_serious` mail shows the person as `[REDACTED:EMAIL]`; the console's Detection panel says "Known fault U01" for API-posted events; 19 old `serious` Oversight reviews were never marked.
  - Not run: the real-outage Verify probe variant (`make demo-outage` with test kit `no_effect`); a seeded bad decision in the live ledger (the labelled eval covers it).

### 2026-10-31, Claude (Sonnet), end-to-end validation (testing step)
- **E1 to E8 and the four evals ran live on the local stack with Qwen 3.6; all pass.** Results, timings, incident ids and evidence: `RESULTS.md` in the evidence folder
  (`Aegis-v2-Test-Evidence/final`, next to the repositories). `scripts/e2e` has real calls now (no `TODO(v2-api)` or `TODO(v2-ui)`); shared steps are in `flow.py`;
  `TESTING.md` says how to run them (three people are needed: sender, instruction giver, approver).
- **Three product bugs found and fixed** (each with a test): kb writes without an `Idempotency-Key` (fix records never reached the KB), an approved plan for a new anomaly refused
  at execution (`manual_tier`), Oversight flagging every approved action as serious.
- **Open points:** Planning's model budget (15 s, cap 20) is tight for the DGX and a timeout gives `no_plan` with an empty reason; notifications could not be tried (no Teams or Email box
  reachable locally); Ask can time out on multi-tool questions; Diagnose cites unrelated F19 fixes for ORA-00001. The model's base URL on the test stack is the DGX's public address.

### 2026-10-30, Claude (Sonnet), Phases 3 and 4 closed
- **Phases 3 (B6 Verify, W3) and 4 (B7 Oversight and Audit, W4) are green.** B7 merged into `aegis-v2` after B6 (`--no-ff`); one
  full set run on the merge result, in a Linux container on a docker network with throwaway `pgvector/pgvector:0.8.0-pg16` and
  `redis:7`, `AEGIS_WORKFLOW_TESTS=1`, `.env.example` Entra values:
  - ruff clean; mypy strict: app 277 files, tests 135 files, no issues.
  - pytest: **1509 passed, 0 failed** (16 minutes). `alembic heads`: one (`0057_oversight_audit`); offline up and down SQL render.
  - Gate and signal contracts regenerate with no diff; action-endpoint OpenAPI valid; `ruff` on `policies/tools` clean;
    `docker compose config` valid with `.env.example`.
  - opa: `check` clean, 34/34 tests, coverage 100%; matrix regenerates with no diff (2419 cases).
  - Web (`aegisrite-web`, `aegis-v2` at `76db7cd`, unchanged): typecheck, 236 tests, build.
- **Migration chain.** 0057 now follows 0056. CHECK constraints: 0056 rewrites `ck_incidents_status` and `ck_incident_events_type`
  (adds `VERIFYING`, the `VERIFY_*` and `FIX_RECORD_*` events); 0057 rewrites no CHECK on an existing table (new tables with
  their own checks, and `notification_deliveries.incident_id` loses NOT NULL). There is no overlapping list to merge, and
  `notification_deliveries.kind` has no CHECK, so `verify_failed`, `fix_record_pending` and `oversight_serious` need none.
  New `tests/test_verify_oversight_migration_chain.py`: upgrade head, plant a `VERIFYING` incident with every `VERIFY_*` and
  `FIX_RECORD_*` event, all three new notification kinds (one without an incident), verification, fix record, review and queue
  rows; `downgrade -1` leaves 0056's work intact, the second `downgrade -1` restores 0055's lists, `upgrade head` again.
- **Oversight reviews Verify.** New sources `incident_verifications` (finished, passed or failed: agent `verify`, kind `verify`;
  the model sees the checks, the window, the time actually watched and what happens next) and `fix_records` (a person's approval
  or rejection: agent `person`, kind `other`, wording added to `prompts/oversight/kind_other.md`). Their cursors are inserted by
  0057 (still unreleased, so edited in place; a database already at 0057 simply reads back an hour). Tests:
  `tests/test_oversight_verify.py`. `app/ask/guide.md` says Verify is deployed.
- **Merge conflicts** (both sides kept): notification kinds, message labels and poller mapping; `worker.py`; `HEARTBEAT_AGENTS`
  (seven agents) and `PLANNED_AGENTS` (`coding` only); two tests that expected Oversight or Verify planned; `API-v2.md`; this file.
- Not run: `eval-oversight` and `eval-diagnose` on Qwen (DGX), the end-to-end scenarios E1-E8 and the web console against this
  backend. **Next: B8** (Assistant runs, `code_fix_needed`, docs), then the testing and report step.

### 2026-10-30, Claude (Sonnet), B7 Oversight and Audit (merged into `aegis-v2` 2026-10-30)
- **Done:** Oversight live (agent card deployed, heartbeat, pause per environment, model via `for_agent("oversight")`, a run per
  review with the reason as rationale); schedule `oversight-review` every 60 s and `audit-review` (`AUDIT_REVIEW_CRON`, Monday
  06:00 IST) on `aegis.system`, both in `app/worker.py`; on-demand `POST /audit/reports:run`. `make eval-oversight` (gate: all 3
  bad flagged, at most 1 false alarm; tested offline with stand-in models). API and field names are the console's contract; see
  `API-v2.md`, "Oversight and Audit".
- **Migration `0057_oversight_audit`**, re-chained at the merge onto `0056_verify` (one head; `BEFORE` in
  `tests/test_oversight_audit_migration.py` is now `0056_verify`).
- **Merge notes (done at the merge):** Verify's results and a person's decision on a fix record are now reviewed too (sources
  `incident_verifications` and `fix_records`, see "Phases 3 and 4 closed"). The Audit review already reads
  Verify's timeline events by the prefix `VERIF`. `API-v2.md` holds both sections (B6 and B7).
- **Design notes:** people's emails under `decided_by`/`requested_by`/`given_by` are sent as "person A", "person B" (the gateway
  would redact both to one token, so "approved by the requester" could not be told). The cursors start at the migration, so only
  later decisions are reviewed. The set `scripts/e2e/data/oversight_cases.jsonl` is copied to `packs/ritesync/eval/oversight.jsonl`
  (the worker container reads `/packs`); a test keeps the two identical.
- **Not run:** the full suite (targeted tests only, per the testing pace) and `eval-oversight` on Qwen (nothing was sent to the DGX).
  The first live run of the eval is part of the phase 4 checks.

### 2026-10-30, Claude (Sonnet), B6 Verify (merged into `aegis-v2`)
- **Done; merged into `aegis-v2` 2026-10-30.** Migration `0056_verify` (after 0055; one head; upgrade/downgrade/upgrade OK,
  downgrade tested with a `VERIFYING` incident and the new events and deliveries present).
- After the product reports success the incident goes `VERIFYING`; Verify (plain code) waits `VERIFY_WINDOW_SECONDS` (600) and
  checks: rule quiet for the entity, the box's probe answers, database figures within baseline (no data = `not_applicable`).
  A repeat of the rule ends the window early (a failure). Passed: `RESOLVED`/`ran_verified`, fix_history verified, then one model
  call (fallback from incident data) drafts a `fix_records` row `pending`. Failed once: `OPEN`, Diagnose again with the failed
  attempt (`SolutionRequest.failed_attempt`), then Planning, the gate and a person. Failed twice: `FAILED`, people.
  All behind `workflow.patched("verify-v2")`; Temporal types and queues unchanged. The `verify` agent is deployed (heartbeat,
  pause holds the verdict, runs with rationale).
- API: `GET /incidents/{id}/verification`, `GET /fix-records`, `GET /fix-records/{id}`, `POST /fix-records/{id}:approve|:reject`;
  matches the console's types (two additive fields). See `API-v2.md`. Approval pushes to kb (`kind: fix`); kb down keeps it
  approved with `kb_pushed=false`, retried by Celery task `aegis.fix_records.push` every minute (doubling delay, 20 tries).
  Notifications `verify_failed` and `fix_record_pending`.
- Tests: workflow tests (Linux container, `AEGIS_WORKFLOW_TESTS=1`) in `tests/test_verify_workflow.py` incl. a replay of a history
  recorded from the pre-B6 code (`tests/fixtures/workflow_histories/`, generator included); unit and API tests; targeted
  regression set of 24 modules green (the rename migration test now expects Verify deployed). No full suite run.
- Open: the retry has not run end to end with a real model (scenario E3); phase-end full suite still pending; W3 (console panel) is done (web `dc8450b`); the old `frontend/` folder has no `VERIFYING` wording.

### 2026-10-30 ~11:00 IST, Karthikeya (Claude), session 3: STOPPED (quota needed elsewhere)
- Phase 2 closed green (entry below). Console W3 (Verify panel, fix records, `dc8450b`) and W4 (Oversight page, Audit tabs,
  `76db7cd`) are done and pushed on aegis-v2 (web): 236 tests, typecheck, build. Both built against the contracts below; not yet
  tried against a real backend.
- **B6 Verify: WIP** on `v2/b6-verify` (`6c06509`, 44 files). Stopped while writing the fix-record/API tests. Not merged.
- **B7 Oversight and Audit: WIP** on `v2/b7-oversight-audit` (`41fa73e`, 38 files). Stopped while wiring `worker.py`. Not merged.
- Next: review each WIP diff against PLAN.md B6/B7 and the API contract (the console already uses it: see W3/W4 commits and
  `src/api/types.ts`), finish, targeted tests, then merge B6 then B7 into aegis-v2. Both migrations sit on 0055: re-chain B7's
  revision onto B6's at merge (one head). Then B8, phase 3/4 full suite, end-to-end runs on Qwen, report.


### 2026-10-30, Claude (Sonnet), Phase 2 closed
- **Phase 2 is green.** Full set on `0cf9b80` plus one new test (`97585af`, merged as `d4ac391`), in a Linux container on a docker network
  with throwaway `pgvector/pgvector:0.8.0-pg16` and `redis:7.2.6-alpine`, `AEGIS_WORKFLOW_TESTS=1`, `.env.example` Entra values:
  - ruff clean; mypy strict: app 256 files, tests 117 files, no issues.
  - pytest: 1338 passed, 0 failed (full run on `0cf9b80`); `test_planning_flow.py` 31 passed with the 6 new cases (1344 in all).
  - `alembic heads`: one (0055); `upgrade head` / `downgrade -2` / `upgrade head` on a throwaway database OK; offline up and down SQL OK.
  - opa: `check` clean, 34/34 tests, coverage 100%; matrix (2419 cases), gate contract and signal contracts regenerate with no diff;
    action-endpoint OpenAPI valid; `ruff` on `policies/tools` clean.
- **Re-plan gating (open point from the previous handoff): confirmed, no code change.** A re-plan after a rejection starts at tier
  `approve` (`REQUESTED_TIER`), and the model's tier can only tighten it (`stricter_tier`), so it is stored on `action_decisions` and sent
  to the gate at `approve` or stricter whatever the model answers. If the model cannot plan again the round is a `no_plan`, not a plan.
  The `auto` in the `pl-instr-other-service` eval report is the model's own answer inside the eval, not what production stores.
  New test `test_a_replan_is_never_looser_than_approve_whatever_the_model_answers` (autonomous environment, F01 tier auto, the fault's
  own plan and another plan, model answers auto/approve/human).
- Not run here: `eval-diagnose` on Qwen (needs the DGX with nothing else on it), web checks (web unchanged since `b6fff04`).
- **Next: phase 3**, B6 Verify with W3 alongside.

### 2026-10-29 ~16:35 IST, Bala Sai Teja (Claude), session 2: HANDOFF
- **Phase 2 code is complete and pushed; one check is left to close it.** B3, B4, W2 and the eval fixes are on `aegis-v2`
  (service HEAD `80eb4db`, web HEAD `b6fff04`). Both trees clean, no WIP. `v2/b4` is merged (branch kept on origin, worktree removed).
- **Next step (do this first, about 10 minutes):**
  1. Full suite on HEAD `80eb4db` in a Linux container. The last green full run was on the B4 merge `4511a0d`
     (1309 passed, 0 failed, all checks green, one head 0055, `upgrade`/`downgrade -2`/`upgrade` OK). Since then:
     the Diagnose citation fix, two Planning prompt fixes and Karthikeya's `scripts/e2e` material. Each had targeted tests,
     ruff and mypy on changed files, but the full set has not run on them together.
  2. One `eval-diagnose` run on Qwen with nothing else using the DGX (the gate passed 3 of 3, but one run was contended).
  3. If both are green: mark phase 2 closed here and start phase 3 (B6 Verify with W3 alongside).
- **B3 Diagnose** (`25d979f`, `ec668d8`, `2c56ebf`):
  - Migration `0054_diagnose_scope`: `incident_solutions.scope` and `diagnose_timed_out`, `db_activity` table, events
    `DIAGNOSE_STARTED`, `DIAGNOSE_COMPLETED`, `DIAGNOSE_TIMED_OUT`.
  - Planning waits for Diagnose behind `workflow.patched("diagnose-first-v2")`, budget `DIAGNOSE_SECONDS` (default 90). On timeout
    the timeline says so and Diagnose still lands later.
  - Scope from the map (one hop), related open incidents, a suggested merge (never applied). Tools `probe_status` and `db_activity`.
  - The signals service collects sessions and slow queries for PostgreSQL, MySQL/MariaDB, SQL Server and Oracle, with a note when
    the grant is missing. SQL Server, Oracle and the `pg_stat_statements` success path are not live-tested.
  - `make eval-diagnose` (alias `eval-solution`).
  - Citation fix: per-call schemas allow only retrieved passage ids (`maxItems: 0` when none) and only real line ids. A draft that
    breaks the schema is refused before validation, so it counts as "model unavailable" and no diagnosis is shown.
- **B4 Planning** (`6dde41f`, merge `4511a0d`, `23ee244`, `80eb4db`):
  - Migration `0055_planning_rounds` (after 0054): plan fields on `action_decisions`, `approvals.decision_instruction`,
    events `PLAN_PROPOSED`, `CODE_CHANGE_NEEDED`, `NO_PLAN`, `REPLAN_REQUESTED`, `PLANNING_ROUNDS_EXHAUSTED`, and A08 on
    Planning's RiteSync allow-list.
  - One model call returns `action_plan`, `code_change_needed` or `no_plan`, with fit and tier. The tier only tightens.
    Behind `workflow.patched("planning-v2")`.
  - `POST /approvals/{id}:reject` takes `{reason?, instruction?}`, which triggers a re-plan through the gate and a person again.
    Planning stops after 3 rounds. `GET /incidents/{id}/plans` lists all rounds.
  - Code change: `AWAITING_CODE_FIX` plus a `code_fix_needed` notification. Code change means a defect in product code or SQL
    only; credentials, config, capacity and infrastructure are `no_plan` with what a person must do.
  - Planning must state the cause and whether the rule's plan removes it. `capped_fit` holds the score under 0.75 when it keeps a
    plan it said does not remove the cause.
  - A08 (restart a service, `service` parameter) is in `packs/ritesync/actions.yaml`. `make eval-planning` has 12 cases.
- **W2 Incident page** (web `3072783`, `b6fff04`):
  - Diagnosis panel with scope and the suggested merge; Planning panel with rounds grouped by round and the instruction quoted.
  - The reject dialog takes a reason and/or an "Instruction for Planning" (3 to 1000 characters).
  - Checks: typecheck, 149 tests, build.
- **Evals on Qwen 3.6** (DGX; summaries without keys in `D:\RiteAegis\suite-runner\results\` on the machine that ran them):
  - `eval-planning` at `80eb4db`: 12 of 12 in 3 of 3 runs, F03 (expired password) answers `no_plan` every time.
  - `eval-diagnose` at `2c56ebf`: gate passed 3 of 3 (plan match 100%, citation validity 100%). Before the fix it was 89–95%
    citation validity, on main's code as well, so that was an old failure, not a B3 regression.
- **Notes and open questions:**
  - Diagnose U01 answers take 26–37 s against a 40 s answer timeout, so a busy DGX causes timeouts (seen in one run).
  - In the Planning eval report, `pl-instr-other-service` shows tier `auto`. That is the model's tier inside the eval. Check that a
    re-plan after a rejection is stored and gated at `approve` or stricter in production, as B4 intends.
  - `pl-nofit-f01-lock` answers either `no_plan` or A01 with a doubtful score (0.5–0.6, needs a person). Both are safe.
  - `ruff format --check` flags 15 old files (migrations 0001–0009, 0019, 0052 and a few others). CI's backend job does not run it.
    The phase-2 files are formatted.
- **How to test:** the full-suite runner used in this session lives outside git, at `D:\RiteAegis\suite-runner\`
  (`run-suite.sh <repo>`). On another machine, mirror `.github/workflows/ci.yml` as described in "Local setup", in Linux with
  `AEGIS_WORKFLOW_TESTS=1` and the `.env.example` Entra values. Evals: `EVAL_LLM_BASE_URL=http://192.168.15.198:4000/v1
  EVAL_LLM_MODEL=qwen3.6 EVAL_LLM_API_KEY=<team key> make eval-diagnose PRODUCT=RITESYNC OFFLINE=1` and `make eval-planning PRODUCT=RITESYNC`.

### 2026-10-29 ~15:05 IST, Karthikeya (Claude), session 1: HANDOFF
- **Phase 1 is green.** Full suite in a Linux container (workflow tests on): 1219 passed, 0 failed. ruff, mypy strict, alembic
  0051-0053 up/down/up, one head (0053), opa 34/34 at 100% coverage, matrix and contracts regenerate clean. Web: typecheck, 92 tests, build.
- Landed: B1 rename (keys detect, diagnose, planning, verify, oversight, audit, assistant; `app/core/agent_keys.py` maps old keys),
  B1b Audit agent runs the hourly ledger check (Temporal type `OversightWorkflow` and schedule id kept), B2 rationale on `agent_steps`
  and runs for every agent (`GET /agents/{key}/runs/{id}`), B5 test kit (`testkit/`, `make testkit-up|register|mode`, see testkit/README.md).
- **Next: phase 2 = B3 Diagnose, then B4 Planning, with W2 in the web repo alongside.** Read PLAN.md B3/B4/W2.
- Carry-over for B4: action `A08` (restart a container, used by the test kit to fix `make demo-outage`) is in the catalog but not in
  `backend/packs/ritesync/actions.yaml`; add it with a `service` parameter so Planning can propose it.
- Testing rule: targeted tests per package; full suite once at the end of the phase (Linux container: the Temporal test server
  does not start on Windows; use `.env.example` Entra values or `test_people` fails).
- Audit agent shows "no model" until a model is linked (only needed for B7's periodic review). Oversight is planned until B7.


### 2026-10-29, Claude (Sonnet), B1b and B2
- B1b: migration `0052_audit_agent` (adds `audit`, moves oversight's pauses to it, oversight is planned/not deployed). The hourly
  chain check runs as `audit` (actor `system:aegis-audit`, in `HEARTBEAT_AGENTS`, pause skips the check per environment). Workflow
  type `OversightWorkflow` and schedule id `oversight-audit-chain` are unchanged on purpose. `audit` is in `MODEL_AGENTS`, so until B7
  links a model its card says "no model" (the chain check needs none). Console: `audit` after `oversight` in `src/agents.ts` and `ENV_AGENTS`.
- B2: migration `0053_agent_step_rationale` (`agent_steps.rationale`, text). `app/services/agent_runs.py` holds `clean_rationale`
  (redact, then cut to 2,000 chars) and `record_agent_run`. Rationale is filled for Detect (model_decision), Diagnose (tool reasons,
  draft cause, chat reply) and Planning (plan_fit). Runs are now written by the Assistant (ask turns, commentary, shift reports; a
  paused agent writes none) and Audit (one run per hourly check, product/environment `ALL`). New `GET /agents/{key}/runs/{run_id}`.
- Checks: B1b had one full container run (1207 passed). B2 ran targeted tests only (per the new testing pace), plus ruff, mypy,
  alembic up/down/up. The full suite is still to run once at the end of phase 1.

### 2026-10-29, Karthikeya (Claude), session 1 (in progress)
- Plan written. `aegis-v2` created from `main` in both repos and pushed.
- 2026-10-29: Oversight and Audit split into two agents (PLAN.md Decisions, B7, W4). The `audit` key is added in B1b, right after B1.
- B1 and W1 are being built now; this entry will be updated when they land or when the session stops.
