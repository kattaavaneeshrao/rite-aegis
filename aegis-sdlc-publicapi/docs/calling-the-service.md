# Calling the SDLC service

This guide explains the contract in [`contracts/sdlc-service.v1.yaml`](../contracts/sdlc-service.v1.yaml) in plain words. The contract is
the source of truth; read it for every field.

## What the service does

You send it a code fix that a person approved. It plans the change, writes a test that fails on today's code, writes the fix, runs the
tests in a sealed sandbox, scans and reviews the change, opens a pull request and waits for CI. **A person merges. The service never
merges.** You follow progress by reading the work item or by receiving signed events.

## The three directions of traffic

| Direction | Who serves it | What it is |
|---|---|---|
| You call the service | the SDLC service | `POST /v1/work-items` and the other `/v1/...` endpoints (below) |
| The service sends you events | **you** (your webhook) | one signed `POST` per event |
| The service calls you | **you** | the approval check, the work context, the model gateway (below) |

## Through the Public API gateway

Clients reach the service through the Public API gateway ([`gateway/`](../gateway)), never directly. The gateway checks
your token, runs its own checks, and calls the service with its own token; the service's events and its calls to you
come through it the same way. So, through the gateway:

- the `aud` of every token you send is **`public-api`** (the gateway's id), not the service's id;
- events and the service's calls to you carry `iss` **`public-api`** and are signed with the gateway's key: check them
  against the gateway's `GET /.well-known/jwks.json`. An event keeps its `jti` (the `event_id`) through the gateway.

The contract states `aegis-sdlc` where it describes the service on its own; that is what the gateway itself uses.

## Getting started

1. **Create an Ed25519 key pair.** Publish the public key as a JWKS (`{"keys": [{"kty": "OKP", "crv": "Ed25519", "kid": "...", "x": "..."}]}`)
   at a URL the service can reach.
2. **Ask the service's operator to register you** (`aegis-sdlc client add <client-id> <name> <webhook-url> <jwks-url>`). Your `client-id`
   is the `iss` of every token you send.
3. **Fetch the gateway's keys** from its `GET /.well-known/jwks.json` (no token needed) so you can check events. During a
   key rotation it publishes two keys; fetch the set again when a token names a key id you do not have.
4. Use [`examples/python/sdlc_client.py`](../examples/python/sdlc_client.py) as a starting point.

## Signing every request

Every call carries `Authorization: Bearer <token>`. The token is a compact JWS signed with Ed25519 (header `alg: EdDSA`, `kid` names your key).

| Claim | Value |
|---|---|
| `iss` | your client id |
| `aud` | `public-api` (the gateway's id); `aegis-sdlc` only when calling the service directly |
| `iat`, `exp` | now, and at most 60 seconds later |
| `jti` | a fresh unique id. It is stored and a repeat is refused |
| `bh` | base64url (no padding) SHA-256 of the **exact body bytes** you send (of the empty string when there is no body) |
| `htm`, `htu` | the method (`POST`) and the path without the query (`/v1/work-items`) of the request. Optional today; when present they must match. Send them: the gateway will require them later |

Because `bh` covers the exact bytes, serialise the JSON once, hash those bytes, and send those same bytes. A token cannot be reused with a
different body. Allow up to 30 seconds of clock difference between you and the service.

A refused token gives `401` with a stable `code`: `malformed`, `bad_alg`, `unknown_kid`, `bad_signature`, `wrong_issuer`, `wrong_audience`,
`expired`, `not_yet_valid`, `lifetime_too_long`, `wrong_request` (the token names another method or path), `unbound` (it names none
and the gateway requires it), `body_mismatch`, `unknown_client`, `replayed`, `jwks_unavailable`. More than the gateway's rate (600
requests a minute per caller by default) gives `429 rate_limited` with `Retry-After`. Send an `X-Request-ID` (8 to 64 characters
from `A-Z a-z 0-9 . _ -`) to find your request in the logs; every answer carries one.

## Submitting a code fix

`POST /v1/work-items` with the header `Idempotency-Key` (1 to 128 characters from `A-Z a-z 0-9 . _ : -`).

```json
{
  "incident_id": "inc-1042",
  "diagnosis_id": "dia-77",
  "plan_id": "plan-31",
  "approval_id": "appr-9",
  "approver": "alex@example.com",
  "requester": "sam@example.com",
  "repository": {"host": "github.com", "owner": "my-org", "name": "my-repo"},
  "base_branch": "main",
  "acceptance_check": "Calling total([]) returns 0 and does not raise.",
  "environment": "staging"
}
```

`environment` is optional: the environment of the repository whose app (set when you registered the repository) Pre QA, Post QA
and the deployment check test. Without it, or when the repository has no app for that environment, the repository's default app is used.

- `202` means stored and intake is running. `200` means the same key and body were already received (you get the stored item).
  `409 idempotency_conflict` means the key was used with a different request.
- **One approval, one work item, for exactly the change that was approved.** `409 approval_already_used` means the approval
  already started a work item (a new work item needs a new approval; the exact retry with the same key still returns the first
  item). The approval is also bound to what the person saw: the repository, `base_branch`, `plan_id`, `diagnosis_id`,
  `environment` and `acceptance_check` of your request must equal what Aegis recorded, or the gateway answers `422
  approval_mismatch` (and the service rejects the item as `approval_mismatch`).
- The **approver must not be the requester**. The service checks this, and asks you to confirm the approval (see below).
- Intake can reject an item with a reason: `approver_is_requester`, `repository_not_allowed`, `daily_limit_reached`,
  `open_pr_limit_reached`, `approval_not_recorded`, `approval_mismatch`, `approval_unverifiable`.

## Registering a repository

Register the repositories you will send work for, so no one has to run the operator's command line. Each call is signed like any other and goes through the gateway.

- `POST /v1/repositories/register` with `{"host": "github", "owner": "my-org", "name": "my-repo", "host_url": null, "base_branch": "main", "environment": "production", "app": {"url": "https://app.example.com", "version_url": null, "allow_writes": false}}`.
  It creates or updates the repository and the app of that environment, and answers `{"registered": true, "repository_id": "...", "checks": {...}}`.
  `host` is `github`, `gitlab`, `bitbucket` or `azure`; `host_url` is only for GitLab (self-managed), Azure DevOps and Bitbucket, and a
  self-managed host must be one the service's operator allowed. `app.url` null removes that environment's app. An app on a loopback,
  link-local, cloud metadata or (unless the operator allowed its network) private address is refused. `app.allow_writes` must be
  `false`: letting the agents send writes to the app is the operator's decision. A failed check does not undo the registration.
- `POST /v1/repositories/check` with `{"host", "owner", "name", "host_url", "base_branch"}` registers nothing and answers
  `{"ok": true, "checks": [{"name": "access", "ok": true, "detail": "..."}]}`: whether the service can reach the repository (GitHub: the Aegis GitHub App is installed),
  the base branch exists and is protected, and CI results can be read.
- `POST /v1/repositories/remove` with `{"host", "owner", "name", "environment"}` drops that environment's app; with `"environment": null` the repository is no longer allowed.

## Following an item

`GET /v1/work-items/{id}` returns the item. Its `status` moves like this:

`RECEIVED` → `ACCEPTED` → `PRE_QA` (the problem is reproduced) → `PLANNING` → `CODING` → `TESTING` → `SCANNING` → `REVIEWING` →
`PR_OPEN` → `DONE` (CI green) → `MERGED` (a person merged) → `DEPLOYING` (the deployed app shows the fix) → `POST_QA` (the fix is
verified on the app) → `RESOLVED`

The service's AI Supervisor decides which step runs next, within fixed gates (no pull request before the checks pass on the latest
change, no deployment check before a merge), so an item may skip or repeat steps; the statuses stay these.

- A failing test, scan, review or CI run, or a request for changes, sends the item back to `CODING`. After **3 rounds** it ends as `FAILED`.
- `ENVIRONMENT_ISSUE`: Pre QA found the environment at fault; confirm the fix with `POST .../environment-resolved`. `NOT_REPRODUCIBLE`
  ends the item when the problem does not reproduce.
- `NEEDS_INFO`: the service asked a question. Read it from the item's `open_question` (or `GET .../questions`) and answer with
  `POST /v1/work-items/{id}/answers` (`question_id`, `answer`, `answered_by`).
- `REJECTED` (intake said no), `CANCELLED` and `FAILED` end an item early.
- `POST .../cancel` (`by`, `reason`) cancels an item. `POST .../changes-requested` (`by`, `comments`) asks for changes to the pull
  request of a `DONE` item; a new round runs. `POST .../revert` (`by`, `reason`) opens a pull request that reverts a merged fix.
- Answers, changes and reverts need the item's repository to be still allowed (`409 repository_not_allowed` otherwise); a cancel
  always goes through.
- `GET .../steps` shows the decisions taken, oldest first. `GET .../events` and `GET /v1/events` list events, oldest first.

## Events (your webhook)

The service `POST`s each event to your webhook with its own signed token (`iss` = the service id, `aud` = your client id).

- Event `type`: see `EventType` in the contract (`accepted`, `rejected`, `needs_info`, `pr_opened`, `done`, `rework`, `merged`,
  `deployed`, `resolved`, `closed`, `failed`, `step`, ...), each with its `data` schema.
- **Check the token against the body bytes before you parse the JSON** (`verify_event` in the example client does it).
- Answer any `2xx` to acknowledge. Anything else is retried after 30 seconds, doubling each time up to an hour.
- **Dedupe on `event_id`** (it is also the token's `jti`): a retried delivery carries the same one. Events of one item arrive in order.
- If your webhook was down, catch up with `GET /v1/events?after=<last event_id>`.

## What the service calls on you

You implement three endpoints. They are in the contract under `/api/v1/...`; the service signs those calls the same way, and you check the token the
same way you check an event.

| Endpoint | Purpose |
|---|---|
| `GET /api/v1/sdlc/approvals/{approval_id}` | Confirm the approval: its incident, the approver and the requester, and whether it is recorded in your ledger. |
| `GET /api/v1/sdlc/work-context/{incident_id}` | The (redacted) incident, diagnosis and plan the Planner needs. |
| `POST /api/v1/internal/llm/{agent}/complete` | A model for one of the service's agents (`sdlc_pre_qa`, `sdlc_planner`, `sdlc_coder`, `sdlc_reviewer`, `sdlc_post_qa`, and the deciders `sdlc_supervisor` and `sdlc_dev_lead`). The service never gets a model's address or key. |

## Errors

Every error body is `{"success": false, "data": null, "error": {"code": "...", "message": "...", "details": {...}}}`. The `code` is stable;
the `message` is for people.

## Things to know

- The service never merges and never gets your credentials. Its tests run with no network and no secrets.
- The Reviewer must use a different model from the Coder. That is configured on your side, where the models live.
- This repository holds the contract and a reference client. The service code is in
  [SDLC-Service](https://github.com/RiteProductsPlatform/SDLC-Service).
