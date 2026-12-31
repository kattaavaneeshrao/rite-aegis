# Aegis v2: API additions

What the service adds for the v2 console. The console (`aegisrite-web`, branch `aegis-v2`, `src/api/types.ts`) was built
against this contract first, so its types are authoritative; where this file and the code disagree, fix the code. Every
response has the usual envelope `{ "success": bool, "data": ..., "error": { "code", "message", "details" } }`. Times are
ISO 8601 with a zone. All paths are under `/api/v1` and need a signed-in person (cookie session).

This file covers B6 (Verify and fix records). Earlier packages' endpoints (`/incidents/{id}/plans`, `:reject` with an
instruction, the Diagnose scope) are described in their handoff entries in `STATUS.md`.

## Verify (B6)

### Incident states, events, outcomes

- Incident status `VERIFYING`: the product reported the action worked and Verify is re-checking (between `EXECUTING` and
  `RESOLVED`). `outcome` stays `running` until it ends: `ran_verified` with `RESOLVED`, `pending` with `OPEN` (retry),
  `ran_failed` with `FAILED` (gave up).
- Timeline events (each also an audit block, actor `system:aegis-verify` or the approving person):

| Event | When | `data` |
|---|---|---|
| `VERIFY_STARTED` | the window opens | `attempt`, `window_seconds`, `ends_at`, `action_code`, `reason` |
| `VERIFY_PASSED` | no check failed | `attempt`, `verification_id`, `window_seconds`, `checks`, `next` (`resolved`), `reason` |
| `VERIFY_FAILED` | a check failed | same, `next` is `retry_diagnose` or `waiting_for_people` |
| `VERIFY_RETRY` | first failure | same as `VERIFY_FAILED`; the incident is `OPEN` again and Diagnose runs with the failed attempt |
| `VERIFY_GAVE_UP` | second failure | same; the incident is `FAILED`, waiting for people |
| `FIX_RECORD_DRAFTED` | after `RESOLVED` | `fix_record_id`, `title`, `drafted_by`, `note`, `actions`, `reason` |
| `FIX_RECORD_APPROVED` / `FIX_RECORD_REJECTED` | a person decided | `fix_record_id`, `title`, `decided_by`, `reason` |

`VERIFY_FAILED` is always followed by `VERIFY_RETRY` or `VERIFY_GAVE_UP` in the same transaction.

### `GET /incidents/{id}/verification`

The incident's latest verification (the highest attempt). 404 `INCIDENT_NOT_FOUND` for an unknown incident, 404
`VERIFICATION_NOT_FOUND` when Verify never ran for it (the console shows nothing).

```json
{
  "state": "checking",
  "attempt": 1,
  "window_seconds": 600,
  "started_at": "2026-10-30T09:41:00Z",
  "ends_at": "2026-10-30T09:51:00Z",
  "finished_at": null,
  "checks": [
    { "name": "Rule F01 stayed quiet on STG_O2C_ORDERS", "kind": "rule_quiet", "status": "pending", "detail": "..." },
    { "name": "Probe of API", "kind": "probe", "status": "pending", "detail": "..." }
  ],
  "next": null
}
```

- `state`: `checking` from the moment the window opens until Verify has judged, then `verified` or `failed`. A
  verification cut short (the incident was closed or a person took it over) reads `failed` with `next: null`.
  (`pending` and `not_started` are in the console's union but the service does not send them: no row is a 404.)
- `attempt`: 1, or 2 after Diagnose and Planning tried again. `window_seconds` is `VERIFY_WINDOW_SECONDS` when the
  attempt started (default 600).
- `checks[].kind`: `rule_quiet` (always has an answer), `probe` (the incident's box), `database` (one per database box the
  incident touches, its own or linked). `status`: `ok`, `failed`, `not_applicable` (no data: never a failure) or
  `pending` (while `checking`). `detail` is a sentence for people.
- `next`: `resolved`, `retry_diagnose` or `waiting_for_people`; null until judged.

### Fix records

A record is drafted once per incident, after it is `RESOLVED`, by Verify's single model call (`drafted_by: "verify"`) or
from the incident's own data when no model can (`drafted_by: "fallback"`, `drafted_note` says why).

```json
{
  "id": "uuid", "incident_id": "uuid", "incident_ref": "INC-F01-0007",
  "product": "RITESYNC", "environment": "LOCAL_STACK",
  "title": "...", "root_cause": "...", "resolution": "...",
  "resolution_type": "action", "verification_outcome": "verified",
  "actions": ["A08 service=loader"],
  "drafted_by": "verify", "drafted_at": "...",
  "status": "pending", "decided_by": null, "decided_at": null, "decision_reason": null,
  "kb_pushed": false,
  "evidence_summary": "...", "drafted_note": null
}
```

`evidence_summary` and `drafted_note` are additive: the console types do not declare them and ignore them.

| Call | Roles | Notes |
|---|---|---|
| `GET /fix-records?product=&status=&limit=&offset=` | any signed-in person | newest first. `product` is case-insensitive, `status` is `pending`, `approved` or `rejected` (422 otherwise), `limit` 1 to 200 (default 50), `offset` from 0. A bare array in `data`. |
| `GET /fix-records/{id}` | any signed-in person | 404 `FIX_RECORD_NOT_FOUND` |
| `POST /fix-records/{id}:approve` | `APPROVAL_ROLES`, fresh sign-in | body `{ "reason": 3 to 500 chars }` (422 otherwise). Returns the record. |
| `POST /fix-records/{id}:reject` | `APPROVAL_ROLES`, fresh sign-in | same body. The record never reaches the knowledge base. |

Errors: 409 `ALREADY_DECIDED` when the record is not `pending` (`details`: `state`, `decided_by`); 403 `INSUFFICIENT_PERMISSIONS`
for a role outside `APPROVAL_ROLES`; 401 `STEP_UP_REQUIRED` for a stale sign-in (the same dependency as approving an
action plan).

Approving pushes the record to the knowledge base: `POST /api/v1/products/{id}/knowledge/records` with `kind: "fix"`
(fields `fix_id` = the incident ref, `title`, `root_cause`, `resolution` plus the actions, `resolution_type`,
`verification_outcome`, `rule_id`, `entity_id`, `error_text`, `opened_at`, `resolved_at`, `time_to_fix_minutes`). If the knowledge base is
down, refuses the record, or quarantines it, the record is still `approved` with `kb_pushed: false`; a Celery task
(`aegis.fix_records.push`, every minute) tries again on a doubling delay (1 minute up to 1 hour, at most 20 tries), and
`kb_pushed` turns true when it takes it. The approving call itself never fails because of the knowledge base.

### Notifications (Teams, email)

Two new kinds, sent to the System Map's Teams and Email boxes like the others and following each box's minimum priority:

| Kind | From event | Text |
|---|---|---|
| `verify_failed` | `VERIFY_RETRY`, `VERIFY_GAVE_UP` | "The fix did not work: <title>", the failed checks, and whether Aegis tries again or needs people |
| `fix_record_pending` | `FIX_RECORD_DRAFTED` | "Fix record waiting for approval: <title>" |

### Settings

| Variable | Default | Meaning |
|---|---|---|
| `VERIFY_WINDOW_SECONDS` | 600 (1 to 3600) | the quiet window after the product reports success |
| `VERIFY_MODEL_SECONDS` | 30 (1 to 120) | how long the model may take to draft the fix record before the fallback |

### The `verify` agent

Deployed (migration `0056_verify`): it beats with the other agents, the per-environment pause switch holds the verdict (the window
runs on; the checks are asked for again every minute until it is resumed) and the fix record is drafted by the fallback
while it is paused. Each verification and each draft is an `agent_run` (capability `verify` or `fix_record`) with its
rationale; `GET /agents/verify/runs/{id}` shows the steps.

## Oversight and Audit

Package B7. Console side: `src/api/oversight.ts` and the Oversight and Audit types in `src/api/types.ts` (the contract; the
field names below match it exactly). Fields marked "extra" are additive and not in the console's types yet.

### Oversight reviews

Reading is for anyone signed in. Marking a review is for the roles that may approve (`APPROVAL_ROLES`) and Admins.

| Method and path | What it does |
|---|---|
| `GET /oversight/reviews` | The reviews, newest first. Query: `product`, `verdict` (`ok`, `concern`, `serious`), `agent` (`detect`, `diagnose`, `planning`, `verify`, `gate`, `person`), `incident_id`, `human` (`agreed`, `disagreed`, `none` = nobody has marked it), `limit` (1 to 200, default 50), `offset`. A value outside these is 422. |
| `GET /oversight/reviews/{id}` | One review. 404 `REVIEW_NOT_FOUND`. |
| `POST /oversight/reviews/{id}:agree` | Body `{note?}` (at most 500 characters). Returns the review. |
| `POST /oversight/reviews/{id}:disagree` | Body `{note}` (3 to 500 characters, required). Returns the review. |
| `GET /oversight/summary?product=` | The counts the page opens with (below). |

A review is marked once. A second `:agree` or `:disagree` is **409 `ALREADY_MARKED`**, with `error.details = {human_by,
human_verdict, human_at}` of the first mark (the console's toast reads `human_by`). Both marks go in the ledger
(`OVERSIGHT_REVIEW_AGREED`, `OVERSIGHT_REVIEW_DISAGREED`, actor the person).

`OversightReview`:

```
id, reviewed_at, product, environment, incident_id | null, incident_ref | null,
agent, decision_kind (detection | diagnosis | plan | gate | approval | rejection | verify | other),
decision_summary, audit_block_id | null, verdict, reason, model | null,
human_verdict | null, human_by | null, human_at | null, human_note | null,
checks: string[]        (extra: what the model compared, one statement each)
```

`audit_block_id` is the ledger block that records the decision, when one is found.

`OversightSummary` (`product` narrows every count; the paused and model flags are for Oversight as a whole in that scope):

```
backlog               decisions waiting for a review (read, not yet reviewed)
reviewed_24h, ok_24h, concern_24h, serious_24h
unreviewed_serious    serious reviews nobody has marked yet, of any age
cap_per_hour          OVERSIGHT_REVIEWS_PER_HOUR (default 120)
paused                the Oversight agent is paused in every environment in scope
has_model             a model is linked to the Oversight agent
```

How reviews get made: the `oversight-review` Temporal schedule starts `OversightReviewWorkflow` on `aegis.system` every 60
seconds. It reads the decisions recorded since a stored cursor per source table (non-shadow detection decisions, Diagnose
results, Planning proposals, the gate's last check before an action, approvals and rejections with the reason and the
instruction, people's feedback on a diagnosis, a person taking an incident by hand or closing it), and reviews the oldest
first with one model call each, within `OVERSIGHT_REVIEWS_PER_HOUR` (spread evenly: a pass reviews at most the cap divided by 60, rounded up, so 120 is 2 a minute); the rest wait in the backlog. Paused (per environment) or
no model: nothing is reviewed and the backlog is kept. A `serious` review opens a Security finding (detection
`oversight_review`) and a notification of kind `oversight_serious` to the environment's Teams and Email boxes.

### Audit reports

Reading is for anyone signed in. Running one is Admin only.

| Method and path | What it does |
|---|---|
| `GET /audit/reports?limit=&offset=` | The interval reviews, newest first (`limit` 1 to 100, default 20). |
| `GET /audit/reports/{id}` | One report, with its findings and sample. 404 `REPORT_NOT_FOUND`. |
| `POST /audit/reports:run` | Body `{reason}` (3 to 500 characters). **202** `{started: true, workflow_id: "audit-review-run"}`. **409 `ALREADY_RUNNING`** while a review is still running. Recorded in the ledger (`AUDIT_REVIEW_REQUESTED`). |

`AuditReport`:

```
id, period_start, period_end, created_at, sample_size, findings_count, summary,
status (complete | partial)
```

`AuditReportDetail` adds:

```
findings: [{severity (info | concern | serious), title, detail, incident_ids: string[], audit_block_ids: string[]}]
sample:   [{incident_id, incident_ref, outcome, note}]      the sampled closed incidents
trigger (schedule | manual), requested_by | null, model | null, reason | null, stats   (extra)
other_items: [{kind (dismissal | oversight_review), ref, outcome, note}]               (extra)
```

`partial` means the Audit agent's model could not answer (no model linked, down, invalid answer): only what code counted is in
the report, `reason` says why, and the period is covered again by the next review. A period with nothing in it is `complete`
with no model call. `stats` holds the counts (closed incidents in the period, dismissals and how many were sampled, Oversight's
verdicts and how many people agreed or disagreed).

How reports get made: the `audit-review` schedule (`AUDIT_REVIEW_CRON`, default `0 6 * * 1`, read in `Asia/Kolkata`) and the
run endpoint start `AuditReviewWorkflow` on `aegis.system`. It covers the period since the last complete report (the first:
seven days), samples up to `AUDIT_REVIEW_SAMPLE` (20) closed incidents, a sample of Detect's dismissals and Oversight's
verdicts, and makes one model call with the Audit agent's model: plan soundness, fit score against the outcome, Verify's
agreement (when Verify results exist), Detect's dismissals, and whether Oversight flagged the right things. The hourly
hash-chain check is a separate schedule and is unchanged. A changed `AUDIT_REVIEW_CRON` needs the schedule deleted once
(`temporal schedule delete --schedule-id audit-review`).

### Settings

`OVERSIGHT_REVIEWS_PER_HOUR` (120), `OVERSIGHT_REVIEW_SECONDS` (45, the budget of one review's model call),
`AUDIT_REVIEW_CRON` (`0 6 * * 1`), `AUDIT_REVIEW_SAMPLE` (20). In `.env.example`.

### Notifications

New kind `oversight_serious`: headline "Oversight flagged a serious problem: <decision>". Its `event_id` is the review's id and its
`incident_id` may be null (a review of a dismissal). It is not held back by a box's minimum priority.

## SDLC integration

Phase 6. An approved code change goes to the SDLC service, which opens a pull request; Aegis follows it, asks the approver
its questions and shows the result in the incident's Code tab. The service's own contract is `contracts/sdlc-service.v1.yaml`.
The console never calls the service: every read and action below goes through Aegis, which signs its calls to the service
(Ed25519 token, `iss` `aegis`, `aud` `aegis-sdlc`, `bh` the body's hash, single-use `jti`) and passes the answer through in the
usual envelope. Paths are under `/api/v1`.

### Console endpoints (signed-in person, cookie session)

Approve and reject need an approver role and a recent sign-in. Answer, cancel and request-changes need the approver role.
`{id}` is the incident's UUID.

| Method and path | Body | Answer |
|---|---|---|
| `POST /incidents/{id}/code-fix:approve` | `{reason}` (3 to 500 chars) | 202, `CodeFixSummary` (status `SUBMITTING` if the service was not reached yet; `last_error` says why and it is retried) |
| `POST /incidents/{id}/code-fix:reject` | `{reason}` | 200, `{incident_id, status: "rejected"}`; the incident stays open for people |
| `GET /incidents/{id}/code` | | `CodeFixSummary` of the latest code fix |
| `GET /incidents/{id}/code/steps?after=0&limit=100&source=` | | the work item's steps, oldest first (a list; `[]` until the service has the work item). By default the progress lines the service pushed as `step` events and Aegis stored (`id` is the position in that list; `kind` `tool_call` or `decision`; no prompts, replies or tool output), or, when none are stored, the service's own step log. `source=service` always asks the service for its full, hash-chained log; `source=events` only for the stored lines. `after` is a step id, `limit` 1 to 500 |
| `GET /incidents/{id}/code/questions` | | every question the coding agent asked, with its answer once given (a list) |
| `GET /incidents/{id}/code/diff` | | the change as the service holds it, passed through |
| `GET /incidents/{id}/code/findings` | | the scanners' and reviewer's findings (a list, `[]` if none) |
| `POST /incidents/{id}/code/answers` | `{question_id (uuid), text}` (1 to 8000 chars) | `CodeFixSummary` |
| `POST /incidents/{id}/sdlc/environment-resolved` | `{note?}` (up to 2000 chars) | `CodeFixSummary`; for a work item in `ENVIRONMENT_ISSUE` (else 409 `NOT_ENVIRONMENT_ISSUE`): the service closes it (reason `environment_resolved`), the step is on the timeline (`CODE_FIX_ENVIRONMENT_RESOLVED`) and in the ledger, and an entry (problem, cause, suggested fix, note) goes to the knowledge base (a failure there is logged only). Approver roles |
| `GET /incidents/{id}/code` (links) | | `CodeFixSummary` carries `pr_url` (alias of `mr_url`) and `pr_number` for "View on GitHub": the merge is decided in GitHub's review, Aegis has no merge approval |
| `POST /incidents/{id}/code:cancel` | `{reason}` | `CodeFixSummary`; the service ends it as cancelled and its `failed` event follows |
| `POST /incidents/{id}/code:request-changes` | `{text}` (3 to 4000 chars) | `CodeFixSummary`; the next round, within three |

Errors: 403 `SELF_APPROVAL` (the approver caused the proposal or raised the incident); 404 `INCIDENT_NOT_FOUND`, 404
`CODE_FIX_NOT_FOUND` (none approved, or the service has no such part); 409 `NOT_AWAITING_CODE_FIX`, `CODE_FIX_IN_PROGRESS`,
`SDLC_NOT_CONFIGURED`, `NO_REPOSITORY` (the product has no repository in `SDLC_REPOSITORIES`), `CODE_FIX_NOT_SENT` (diff
before the service has the work item), `NO_OPEN_QUESTION` / `QUESTION_MISMATCH`, `ALREADY_FINISHED` / `CODE_FIX_ENDED`,
`NOT_DONE` (request-changes unless status is `DONE`); 502 `SDLC_UNAVAILABLE` and `SDLC_AUTH_FAILED` when the service
cannot be reached or refuses Aegis's token. A 400, 409 or 422 from the service is passed on with its code upper-cased.

`CodeFixSummary`:

```
incident_id, work_item_id | null, status, round, max_rounds (3), not_reproduced, not_reproduced_reason | null,
mr_url | null, approval {approval_id, approver, requester, reason, approved_at}, repository, base_branch,
open_question {id, question, stage | null, asked_at | null, reminder} | null,
end_reason | null, end_detail | null, summary (plan, test files, change summary, files) | null,
attempts, last_error | null, next_attempt_at | null, work_item_count, created_at, updated_at
```

`status`: `SUBMITTING`, `SUBMIT_FAILED`, `RECEIVED`, `ACCEPTED`, `REJECTED`, `NEEDS_INFO`, `CODING`, `PR_OPEN`, `DONE` (CI is
green, waiting for a person), `MERGED`, `CLOSED`, `FAILED`, `CANCELLED`. Active: all but `SUBMIT_FAILED`, `REJECTED`,
`MERGED`, `CLOSED`, `FAILED`, `CANCELLED`.

### Endpoints the SDLC service calls (signed token, no session)

Every call carries the service's token (`iss` `aegis-sdlc`, `aud` `aegis`, `bh`, `jti`, lifetime at most 60 s). Refusals are
401 (`malformed`, `bad_alg`, `unknown_kid`, `bad_signature`, `wrong_issuer`, `wrong_audience`, `expired`, `not_yet_valid`,
`lifetime_too_long`, `body_mismatch`, `replayed`), 413 `body_too_large`, 503 `jwks_unavailable` / `store_unavailable`.

| Method and path | What it does |
|---|---|
| `GET /sdlc/approvals/{approval_id}` | Single-use `jti`. `{approval_id, incident_id, approver, requester, recorded_in_ledger, repository{host,owner,name}, base_branch, plan_id, diagnosis_id, environment, acceptance_check_sha256}` (the last six say what was approved, from the request stored at approval; the caller refuses a work item that differs in any); `recorded_in_ledger` is true only when the audit ledger holds the `CODE_FIX_APPROVED` block. 404 `approval_not_found`. |
| `POST /sdlc/events` | The `jti` is the `event_id` and is not consumed: a retry sends the same one. Body `EventEnvelope`: `{event_id (ULID), type, work_item_id, client_reference {incident_id, approval_id}, occurred_at, round, data}`. 204. A repeat `event_id` or a late copy is acknowledged and changes nothing. 422 `invalid_request`; 503 `CORE_UNAVAILABLE` when the incident's workflow could not be told (the service delivers again). |
| `POST /internal/llm/{agent}/complete` | One model call for `sdlc_planner`, `sdlc_qa`, `sdlc_coder` or `sdlc_reviewer`. Body `{messages: [{role: "system" or "user", content, label?}], schema?, max_tokens (default 4096, up to 16384), timeout_seconds (1 to 300), incident_id?}`; a part with a `label` is data (quoted, screened, never an instruction). Answer `{content or null, structured or null, model_alias, latency_ms, usage {input_tokens, output_tokens, attempts}, flagged_lines, run_id}`. Errors: 404 `unknown_agent` / `incident_not_found`; 409 `agent_paused`; 422 `invalid_request` / `invalid_schema`; 429 `rate_limited` (with `Retry-After`; `SDLC_LLM_CALLS_PER_MINUTE` per agent); 502 `model_error` / `invalid_output`; 503 `no_model` (no model linked, or the agent has no registry row; no model is asked), `model_down`; 504 `model_timeout` / `no_time`. |
| `GET /sdlc/work-context/{incident_id}` | Read-only. `{incident {id, key, title, summary, product, environment, entity, rule_id, priority, status, first_seen_at, last_seen_at}, evidence: string[] (redacted, latest 100), evidence_truncated, diagnosis {id, version, cause, steps, risks, confidence} or null, plan {id, round, plan_kind: "code_change_needed", code_change, decided_at} or null, approval {id, state, decided_by, requested_by} or null}`. `incident_id` is the key or the UUID. 404 `not_found`; 409 `not_awaiting_code_fix` (the incident is not waiting for a code fix and has no approved code-fix approval). |

Event `type` and what its `data` may carry: `accepted`; `rejected` (`reason`, `detail`); `needs_info` (`question_id`,
`question`, `stage`, `reminder`); `not_reproducible` (`reason`); `pr_opened` (`pr_url`, `pr_number`, `branch`); `done`
(summary); `rework` (`round`, `cause`, `details`); `merged` (`merged_by`); `closed` (`closed_by`); `failed` (`reason`,
`detail`; reason `cancelled` ends the work item as `CANCELLED`); `step` (`stage`, `step`, `tool`, `outcome`, `summary`: one
line of the agent loop, at most 200 characters, no prompts or output). A `step` event is stored and shown by `GET
/incidents/{id}/code/steps`; it changes nothing else (not the work item, the timeline, the audit ledger or the workflow, and
it is not held to the order check).

Any path that matches no route answers 404 `{success: false, data: null, error: {code: "not_found", ...}}`, and a wrong
method 405 `method_not_allowed`, in the same envelope.

### Timeline event types (each also an audit block where a person or a decision is involved)

| Event | When | `data` |
|---|---|---|
| `CODE_FIX_APPROVED` | a person approved the code change | `approval_id`, `approver`, `requester`, `repository`, `base_branch`, `plan_id`, `code_change`, `reason` |
| `CODE_FIX_REJECTED` | a person turned it down | `approver`, `requester`, `plan_id`, `reason` |
| `CODE_FIX_SUBMITTED` | the service stored the work item | `approval_id`, `work_item_id`, `attempts`, `already_stored` |
| `CODE_FIX_SUBMIT_FAILED` | gave up sending it | `approval_id`, `attempts`, `error`, `retryable`, `reason` |
| `CODE_FIX_ACCEPTED` | event `accepted` | `work_item_id`, `round` |
| `CODE_FIX_REFUSED` | event `rejected` | `reason`, `detail` |
| `CODE_FIX_QUESTION` | event `needs_info` | `question_id` (as `id`), `question`, `stage`, `asked_at`, `reminder`, `approver` |
| `CODE_FIX_ANSWERED` | a person answered | the question id and who answered |
| `CODE_FIX_NOT_REPRODUCED` | event `not_reproducible` | `reason` |
| `CODE_FIX_PR_OPENED` | event `pr_opened` | `pr_url`, `pr_number`, `branch` |
| `CODE_FIX_READY` | event `done` (CI is green) | `pr_url`, `summary`, `approver` |
| `CODE_FIX_REWORK` | event `rework` | `round`, `max_rounds`, `cause`, `details` |
| `CODE_FIX_CHANGES_REQUESTED` | a person sent it back | the comments and who |
| `CODE_FIX_CANCEL_REQUESTED` | a person asked to cancel | `reason` and who |
| `CODE_FIX_MERGED` | event `merged` | `pr_url`, `merged_by`, `summary` |
| `CODE_FIX_CLOSED` | event `closed` (not merged) | `pr_url`, `closed_by` |
| `CODE_FIX_FAILED` | event `failed` | `reason`, `detail`, `approver` |

Entries from the service also carry `work_item_id`, `round` and `event_id`.

### Notification kinds

`code_fix_question` (the coding agent needs the approver's answer; sent for `CODE_FIX_QUESTION`), `code_fix_review` (the pull
request is ready; `CODE_FIX_READY`) and `code_fix_failed` (`CODE_FIX_FAILED`, `CODE_FIX_CLOSED`, `CODE_FIX_REFUSED`,
`CODE_FIX_SUBMIT_FAILED`). They are not held back by the box's priority.

### Settings

`SDLC_SERVICE_URL`, `SDLC_CLIENT_ID`, `SDLC_SERVICE_ID`, `SDLC_TIMEOUT_SECONDS`, `SDLC_SUBMIT_MAX_ATTEMPTS`,
`SDLC_REPOSITORIES` (outbound); `SDLC_INBOUND_JWKS_URL`, `SDLC_INBOUND_ISSUER`, `SDLC_INBOUND_AUDIENCE`,
`SDLC_INBOUND_SKEW_SECONDS`, `SDLC_INBOUND_MAX_LIFETIME_SECONDS`, `SDLC_INBOUND_JWKS_CACHE_SECONDS`,
`SDLC_INBOUND_MAX_BODY_BYTES`, `SDLC_LLM_CALLS_PER_MINUTE` (inbound). See `.env.example`.
