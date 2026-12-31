# End-to-end run of the SDLC v5 flow: results

Last run: 12 Nov 2026 (local time 02:07 to 02:15), `e2e/run.sh --fresh`, on Windows 11 with Docker Desktop.

**Result: the incident reached `RESOLVED`. Model: REAL (Qwen 3.6 through the local LLM gateway), not scripted.** The same flow
passed three times in a row on a fresh stack (484 s, 523 s, then this run's 467 s with all four fixes below).

## What ran

| Part | Real or double |
|---|---|
| SDLC service (api, worker, beat, sandboxd with the real sandbox containers, Postgres, Redis) | real, this branch |
| Public API gateway (`SDLC---PublicAPI/gateway`, step 1 checks, signing both ways) | real |
| Model | real: `ritesync-local-llm-gateway-1` (OpenAI-compatible `/v1/chat/completions`, upstream Qwen 3.6 on the DGX). `fake-aegis` translates the service's `/api/v1/internal/llm/{agent}/complete` calls to it (`response_format: json_schema`) |
| Aegis | double (`e2e/fake-aegis`): approval check, work context, events webhook, knowledge-base search (one canned past incident), model translation. Verifies the gateway's tokens |
| GitHub | double (`e2e/mock-github`): App installation and token, branch protection, pull requests, labels, comments, check runs and suites. Backed by a real bare git repository served over TLS as `github.com` (docker network alias) so the sandbox clones and pushes unchanged; pushes need the token the mock issued. CI = the demo app's pytest on the commit; CD = export of the commit to the deploy volume. Merge is an admin call (the human reviewer) |
| Demo app | `e2e/demo-app` (stdlib Python; bug: `total()` drops the last item), run by `e2e/demo-app-runner`, which restarts it on the commit CD publishes |

## The run (timings from the work item's status changes)

```
SUBMIT via gateway: HTTP 202 (step 1 checks: allow-list, distinct people, approval via Aegis, daily limit)
02:07:04 RECEIVED -> 02:07:09 PRE_QA -> 02:07:54 PLANNING -> 02:08:40 CODING -> 02:10:27 TESTING -> 02:11:23 SCANNING
-> 02:11:44 REVIEWING -> 02:12:29 PR_OPEN -> 02:13:20 DONE (CI green on the PR; the "reviewer" merges it)
-> 02:14:20 POST_QA (merged, deployed) -> 02:14:40 RESOLVED          total 467 s
```

- Pre QA reproduced the bug on the running app (`/total?items=3,4,5` answers 7), read the code, searched the knowledge base.
- Coding agent changed `range(len(items) - 1)` to `range(len(items))` and added `tests/test_total_regression.py` (3 tests).
  Dev QA: work tree 6 passed, base 3 passed; the RED gate (added tests on base code) passed. Checked by hand afterwards: the
  new tests on the unchanged code give `3 failed, 3 passed`.
- Scanners: clean. Reviewer: approve (0 blockers). PR agent: branch `aegis/fix-INC-DEMO-1-<id>`, pull request #1.
- Deployment checker: CI green on the merge commit and `/version` showed it.
- Deployed SHA vs app: merge commit `40d1a2a96b9cd1fc5b4717f5bdf98404dd0fb46a`, `/version` the same (match YES).
  After: `/total?items=3,4,5` answers 12, `/total?items=10` answers 10 (before: 7 and 0).
- Post QA verified the same requests on the deployed app, then `RESOLVED`.
- Events at fake Aegis, in order, each verified: `accepted`, `pr_opened`, `done`, `merged`, `deployed`, `resolved` (+38 `step`).
- Audit ledger through the gateway: 90 entries. Sub ledger: `status: resolved`, one attempt with pull request, deployment and
  post QA parts with `pull_request.merged_sha` equal to the deployed commit (full JSON in `e2e/.out/sub-ledger.json` after a run).
- Model: 22 calls, about 81k input and 3.5k output tokens, 0 invalid outputs, 0 repairs.

## Problems found and fixed on this branch (service code, each with a unit test, separate commits)

1. `src/aegis_sdlc/integrations/clients/registry.py`: `adapter_for` only knew client `aegis`, so the Public API (client `public-api`, the v5
   single client) got the adapter that cannot verify and every item ended `approval_unverifiable`.
2. `src/aegis_sdlc/cli.py`: `aegis-sdlc beat` died in the runtime image (`Permission denied: celerybeat-schedule`, uid 10001,
   read-only-for-it `/app`), so there was no tick, no GitHub poller and no event sweep. The schedule file now goes to `/tmp`
   (`SDLC_BEAT_SCHEDULE_FILE`).
3. `src/aegis_sdlc/ai/gateway.py`: the request was serialised with `sort_keys=True`, which reordered the reply schema to
   `args, thought, tool`. A model behind structured output writes properties in schema order, so it wrote the arguments before
   its reasoning; the real model finished Pre QA without `error_signature` and `acceptance_criteria` five times while its
   `thought` said it would add them (`pre_qa_format_errors`). Insertion order is kept now.
4. `src/aegis_sdlc/services/sub_ledger.py`: `pull_request.merged_sha` was read from keys nothing writes, so the sub ledger always
   showed `null`; it now uses `summary.deployed.head_sha`.

## Harness issues (not service bugs)

Postgres health check passed during first-start init (use TCP); the workspace image needs the mock CA; one model, so the
reviewer-independence check (`ReviewerNotIndependent`) needs distinct aliases.

## Honest limits of this run

- **One model.** The Coder and the Reviewer ran on the same Qwen weights. `fake-aegis` names them `qwen3.6 (<agent> seat, one shared
  model)` so the independence check passes; real independence needs a second model in Aegis.
- GitHub is a double: the App JWT (RS256) is made but not verified, the branch protection answer is canned (`main` protected),
  webhooks are not used (the poller, `SDLC_GITHUB_POLL_SECONDS=30`), and nothing was run against github.com.
- Not exercised: `environment_issue` and `environment-resolved`, `not_reproducible`, rework rounds (`rework` events), Post QA
  failure and its one retry, `NEEDS_INFO` questions, the incident closure endpoint and the Aegis 7-day Oversight watch (Aegis is a
  double), stop/resume, the daily and open-PR limits, app writes (`--allow-writes`), `app_auth_env`.
- Pre QA and Post QA were exercised against a read-only app profile only.
- The prompts, model sampling (temperature 0.7, top_p 0.8, presence_penalty 1.0, thinking off) and the model are the harness's
  choice; Aegis's real gateway may differ.

## How to run

```
e2e/run.sh --fresh [--scenario NAME] [--down]      # about 10 minutes for code-fix; needs Docker, Python 3 with cryptography, openssl, the local LLM gateway container
```

Output: `e2e/.out/last-run-<scenario>.txt` (the report), `e2e/.out/stack-<scenario>.log`. The stack stays up afterwards (project `sdlc-e2e`); remove it with
`docker compose -p sdlc-e2e -f e2e/docker-compose.yml --env-file e2e/.env.e2e --profile tools down -v`.

## Round 2: the paths round 1 did not exercise (12 Nov 2026)

`e2e/run.sh --fresh --scenario NAME` (`code-fix` stays the default). Each scenario has its own incident (fake Aegis, `E2E_SCENARIO`),
its own seed code where needed (`e2e/make_seed.py`) and its own checks in `driver.py` (the run exits non-zero if one fails). Real model
(Qwen 3.6), prompts untouched, fresh stack per scenario, stack torn down at the end. No service or gateway bug was found: no service
code changed in this round.

| Scenario | Expected | Actual | Attempts | Duration (item / whole run) | Notes |
|---|---|---|---|---|---|
| `environment` | Pre QA -> `ENVIRONMENT_ISSUE`, event `environment_issue`; `environment-resolved` through the gateway -> `CLOSED` (`environment_resolved`), event `closed` | as expected, 8/8 checks | 1 | 66 s to the issue / 3 m 17 s | Seed: correct code, `/pay` answers 503 "PAYMENTS_URL is not set". Model read `app.py`, saw the env check, suggested setting the variable ("a configuration change, not a code change"). No PR. A second `environment-resolved` answers 409. 4 model calls |
| `not-reproducible` | `NOT_REPRODUCIBLE`, event `not_reproducible`, no PR | as expected, 5/5 checks | 1 | 68 s / 3 m 47 s | Seed: correct code. Incident claims `/total?items=2,2` gives 3; the model requested it on the app, got 4, said the report was not observed. `reproducible=false`, mock GitHub has no PR. 7 model calls |
| `closure` | `code-fix` reaches `RESOLVED`; closure `closed` then `reopened` through the gateway | as expected, 9/9 checks | 1 | 460 s / 10 m 8 s | Sub ledger `status` closed, then reopened, with the closure object (`by`, `note`, `at`); audit ledger 90 -> 91 -> 92 entries, one `incident_closure` each; closure of an unknown incident answers 404 |
| `review-rework` | the Code reviewer sends the item back at least once, then it resolves | try 1: `RESOLVED`, no rework (check failed). Try 2: 2 rework rounds, then `RESOLVED` (2/2 checks) | 2 | try 1 459 s; try 2 1062 s | Try 1 asked only for "negative price -> 400": the Planner carried it over and the Coder implemented and tested it in the first round. Try 2 (acceptance note with four extra requirements: negative price, empty list, price above 100000, `count` field) gave `rework` events for rounds 2 and 3, `RESOLVED` in round 3. 44 model calls, about 211k input tokens |

Notes and limits of round 2:

- The `review-rework` rework was real but is worth reading precisely: in both rounds the model reviewer itself said `approve`; the
  service's own acceptance gate turned the verdict into `request_changes` with one blocker, "acceptance criterion not shown: ..."
  (the whole acceptance note is treated as one criterion that has to be evidenced in the diff or tests). So this exercised the rework
  loop, the `rework` event and the round counter, but not a model-written change request. Whether a gate that blocks on the full
  acceptance text is too strict for long notes is a design question for the owner; nothing was changed.
- The acceptance requirements were added to the `acceptance_check` of the work item (Aegis's side), not to the model prompts.
- Closure was checked on a `RESOLVED` incident only. Not checked: whether a later consolidation overwrites a `closed` or `reopened`
  sub ledger status, a reopened incident being attempted again (the Planner reading the sub ledger), or a closure before the item is final.
- Still not covered: Post QA failure and its retry, `NEEDS_INFO` questions, stop/resume, the daily and open-PR limits, app writes
  (`--allow-writes`), `app_auth_env`, a second model for the reviewer, and anything against real GitHub or the real Aegis.
- Output: `e2e/.out/last-run-<scenario>.txt` and `e2e/.out/stack-<scenario>.log` (ignored by git).
