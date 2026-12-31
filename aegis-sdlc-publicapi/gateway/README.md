# Public API gateway

Aegis and the SDLC service talk only through this gateway. Neither one calls the other directly.

Each side signs its requests with its own Ed25519 key. The gateway checks each signature, runs its own checks, and sends the request on with its own signature. The gateway publishes its public key at `/.well-known/jwks.json`.

## Routes

| Route | Caller | Goes to | Notes |
|---|---|---|---|
| `POST /v1/work-items` | Aegis | SDLC service | Runs the Step 1 checks first. |
| `GET`, `POST`, `PUT`, `PATCH`, `DELETE` on `/v1/work-items/{path}` | Aegis | SDLC service | An empty path is a 404. |
| `POST /v1/repositories/register` | Aegis | SDLC service | Refused (403 `repository_not_permitted_by_operator`) when the operator's file is set and does not list the repository. After a 200, the repository joins the caller's allow-list (see below). |
| `POST /v1/repositories/check` | Aegis | SDLC service | Nothing changes here. |
| `POST /v1/repositories/remove` | Aegis | SDLC service | With no `environment`, after a 200 (or a 404) the repository leaves the caller's allow-list. |
| The same methods on `/v1/incidents/{path}` | Aegis | SDLC service | |
| `GET /v1/events` | Aegis | SDLC service | |
| The same methods on `/api/v1/sdlc/{path}` | SDLC service | Aegis | |
| The same methods on `/api/v1/internal/llm/{path}` | SDLC service | Aegis | Allows 120 seconds for a reply, not 30. Bodies may be up to `PUBLIC_API_MAX_LLM_BODY_BYTES`. |
| `POST /v1/client-events` | SDLC service | Aegis events URL | Keeps the token's `jti`, so Aegis can drop repeats. |
| `GET /healthz` | Anyone | Nothing | Answers `{"status": "ok"}` while the process runs. |
| `GET /readyz` | Anyone | Nothing | `{"status": "ready"}` when Redis answers, else 503 `not_ready`. The image's healthcheck uses it. |
| `GET /.well-known/jwks.json` | Anyone | Nothing | The gateway's public key, and any key of `PUBLIC_API_EXTRA_JWKS_FILE` (see Key rotation). |
| `GET /metrics` | The operators' scraper | Nothing | Only when `PUBLIC_API_METRICS_TOKEN` is set, with `Authorization: Bearer <that token>`. Prometheus counters: requests by route group and status, refusals by code. |
| `GET /docs`, `GET /openapi.json` | Anyone | Nothing | Only when `PUBLIC_API_OPENAPI_FILE` is set: Swagger UI, and the contract as this gateway serves it (titled SDLC Public API, its address as the server, routes grouped, `/readyz` left out). |

Each caller must use a token from its own side. Aegis's token on an SDLC route gets `wrong_issuer`.

The receiving service's status code and body pass through unchanged, with only these headers: `Content-Type`, `Retry-After`,
`Cache-Control`, `ETag`, `Last-Modified` (never `Set-Cookie`, `Location` or the upstream's own headers). An answer larger than
`PUBLIC_API_MAX_RESPONSE_BYTES` gets 502 `upstream_response_too_large` instead. Every answer carries `X-Request-ID` (the
caller's, when it is 8 to 64 characters from `A-Z a-z 0-9 . _ -`, else a new one) and `X-Content-Type-Options: nosniff`; the
request id is also sent on to the receiving service and is on every log line.

The gateway's own tokens carry `htm` and `htu`: the method and path of the request they are for.

## Checks and error codes

Every error has this shape:

```json
{"success": false, "data": null, "error": {"code": "daily_limit_reached", "message": "Daily pull request limit reached for this repository"}}
```

The checks run in this order. The first failure wins.

**1. Size.** A body over `PUBLIC_API_MAX_BODY_BYTES` gets 413 `body_too_large`. A body on `/api/v1/internal/llm/{path}` is held to `PUBLIC_API_MAX_LLM_BODY_BYTES` instead. This check runs first, on every route, before the token is read. A declared Content-Length is checked first. Otherwise the bytes are counted as they arrive.

**2. Token.** Every route except `/healthz`, `/readyz` and the JWKS document needs `Authorization: Bearer <token>`. The token is
checked before the body is read; the body's hash (`bh`) is checked once it is read. A token whose `kid` is not in the caller's
cached key set makes the gateway fetch the set again (at most every `PUBLIC_API_JWKS_REFETCH_SECONDS`), so a caller's key
rotation works at once; when the set cannot be fetched, the last one is used for up to `PUBLIC_API_JWKS_STALE_SECONDS`.

| Code | Status | Meaning |
|---|---|---|
| `malformed` | 401 | The header is missing or wrong, or the token is not a valid token. |
| `bad_alg` | 401 | The header `alg` is not `EdDSA`. |
| `unknown_kid` | 401 | The caller's published keys have no key with this `kid`. |
| `bad_signature` | 401 | The signature does not match. |
| `wrong_issuer` | 401 | The token came from the other side. |
| `wrong_audience` | 401 | The token is for another service. |
| `not_yet_valid` | 401 | `iat` is more than the clock skew in the future. |
| `expired` | 401 | `exp` is more than the clock skew in the past. |
| `lifetime_too_long` | 401 | `exp` minus `iat` is longer than the token lifetime setting. |
| `wrong_request` | 401 | The token's `htm` or `htu` names another method or path than the request's. |
| `unbound` | 401 | The token has no `htm` and `htu`, and `PUBLIC_API_REQUIRE_REQUEST_BINDING` is on. |
| `rate_limited` | 429 | The caller made more than `PUBLIC_API_RATE_LIMIT_PER_MINUTE` requests this minute. `Retry-After` says when to try again. |
| `body_mismatch` | 401 | The token was signed for a different body. |
| `replayed` | 401 | The `jti` was used before. |
| `jwks_unavailable` | 503 | The caller's keys cannot be fetched. |
| `store_unavailable` | 503 | The replay store (or the rate counter) cannot be reached. |

**3. Step 1 checks.** These run only on `POST /v1/work-items`, in this order.

| Code | Status | Meaning |
|---|---|---|
| `invalid_request` | 422 | The body is not a work item request. A field is missing or has the wrong type. |
| `repository_not_allowed` | 422 | The repository is not in the caller's allow-list. |
| `repository_not_permitted_by_operator` | 403 | `register` for a repository the operator's file (`PUBLIC_API_REPOSITORIES_FILE`) does not list. Add it to the file; the API cannot extend the file. |
| `approver_is_requester` | 422 | The approver and the requester are the same person. Case is ignored. |
| `approval_not_recorded` | 422 | Aegis does not record this approval, or it is another person's or incident's. |
| `approval_mismatch` | 422 | The approval was given for another change: Aegis recorded a different repository, base branch, plan, diagnosis, environment or acceptance check (compared by SHA-256) than this request carries. |
| `approval_already_used` | 409 | The approval already started a work item. One approval starts one work item; only the exact retry (same `Idempotency-Key`) of that request passes. An approval is given back when the request created no item. |
| `approval_unverifiable` | 503 | Aegis could not be asked, or did not answer properly. Retry later. |
| `daily_limit_reached` | 422 | This caller has reached `PUBLIC_API_DAILY_PR_LIMIT` for this repository today (UTC). |
| `limit_unavailable` | 503 | The daily counter cannot be read. Retry later. |
| `allow_list_unavailable` | 503 | The repositories registered through the API cannot be read (Redis). Retry later. Also the answer to `register` or `remove` when the allow-list could not be saved: send the same request again. |

The request must carry `base_branch`, `plan_id`, `diagnosis_id` and `acceptance_check` (and `environment` when the approval named one): they are compared with what Aegis recorded at approval, so an approval cannot be reused for another repository or other instructions. The gateway marks an approval as used in Redis (`approval:<caller>:<approval_id>`, kept 400 days) before forwarding.

The daily limit is taken atomically: a slot is reserved before the request is forwarded, so two requests at the same moment cannot
both take the last one, and it is given back when the SDLC service creates no new item (a repeat, a refusal, an error).

**Later actions on a work item.** `answers`, `changes-requested` and `revert` on `/v1/work-items/{id}/...` start or continue work, so
the item's repository must still be in the caller's allow-list: otherwise 409 `repository_not_allowed`. The gateway remembers each
new item's repository; for an item it does not know (created before this check), it asks the SDLC service and matches the
`owner/name`. A `cancel` always goes through. These actions get no new approval check and do not count against the daily limit.

**4. Other errors.**

| Code | Status | Meaning |
|---|---|---|
| `invalid_path` | 400 | The path has a `.` or `..` segment. |
| `not_found` | 404 | No such route, or an empty path under `/v1/work-items/`. |
| `method_not_allowed` | 405 | The route exists, but not for this method. |
| `upstream_unavailable` | 502 | The receiving service cannot be reached, or it timed out. |
| `upstream_response_too_large` | 502 | The receiving service's answer is larger than `PUBLIC_API_MAX_RESPONSE_BYTES`. |

## Settings

Every setting is an environment variable with the `PUBLIC_API_` prefix. `.env.example` lists them all.

| Variable | Default | Meaning |
|---|---|---|
| `PUBLIC_API_SERVICE_ID` | `public-api` | This gateway's id. It is the `aud` the gateway expects and the `iss` it sends. |
| `PUBLIC_API_SIGNING_KEY_FILE` | required | The gateway's Ed25519 private key, as a PKCS#8 PEM file. |
| `PUBLIC_API_SIGNING_KEY_ID` | `public-api-1` | The `kid` in the gateway's tokens and in its published keys. |
| `PUBLIC_API_EXTRA_JWKS_FILE` | none | A JWKS file of other public keys to publish next to the signing key (see Key rotation). Public Ed25519 keys only; the gateway does not start otherwise. |
| `PUBLIC_API_AEGIS_BASE_URL` | required | Base URL of Aegis. |
| `PUBLIC_API_AEGIS_JWKS_URL` | required | Where Aegis publishes its public keys. |
| `PUBLIC_API_AEGIS_CLIENT_ID` | `aegis` | Aegis's id. It is the `iss` of Aegis's tokens and the `aud` of the gateway's tokens to Aegis. |
| `PUBLIC_API_AEGIS_EVENTS_URL` | required | Where the gateway sends events from the SDLC service. |
| `PUBLIC_API_SDLC_BASE_URL` | required | Base URL of the SDLC service. |
| `PUBLIC_API_SDLC_JWKS_URL` | required | Where the SDLC service publishes its public keys. |
| `PUBLIC_API_SDLC_SERVICE_ID` | `aegis-sdlc` | The SDLC service's id. It is the `iss` of its tokens. |
| `PUBLIC_API_CLOCK_SKEW_SECONDS` | `30` | Clock difference allowed when checking `iat` and `exp`. |
| `PUBLIC_API_TOKEN_LIFETIME_SECONDS` | `60` | Longest token lifetime accepted. Also the lifetime of tokens the gateway sends. |
| `PUBLIC_API_JWKS_CACHE_SECONDS` / `_REFETCH_SECONDS` / `_STALE_SECONDS` | `300` / `30` / `3600` | How long a caller's key set is reused; the shortest gap between fetches for an unknown `kid`; how long past its time a key set is still used when it cannot be fetched. |
| `PUBLIC_API_REQUIRE_REQUEST_BINDING` | `false` | Refuse tokens without `htm` and `htu` (`unbound`). Turn on once Aegis and the SDLC service send them. |
| `PUBLIC_API_RATE_LIMIT_PER_MINUTE` | `600` | Requests one caller (one `iss`) may make per minute. |
| `PUBLIC_API_MAX_BODY_BYTES` | `1048576` | Largest request body accepted, except on the model route. |
| `PUBLIC_API_MAX_LLM_BODY_BYTES` | `4194304` | Largest request body accepted on `/api/v1/internal/llm/{path}`. |
| `PUBLIC_API_MAX_RESPONSE_BYTES` | `8388608` | Largest answer a receiving service may give through the gateway. |
| `PUBLIC_API_REDIS_URL` | `redis://localhost:6379/0` | Redis, for the replay store, the counters, the allow-list changes and the metrics. With a password: `redis://:<password>@host:6379/0` (compose builds it from `REDIS_PASSWORD`). |
| `PUBLIC_API_REPOSITORIES_FILE` | none | The allow-list file. With no file, no repository is allowed. |
| `PUBLIC_API_DAILY_PR_LIMIT` | `20` | New work items allowed per caller and repository each day (UTC). |
| `PUBLIC_API_WORKERS` | `2` | Worker processes (the image's start command). Everything shared lives in Redis, so any number works. |
| `PUBLIC_API_LOG_LEVEL` / `PUBLIC_API_LOG_FORMAT` | `INFO` / `json` | Log level; `json` (one object per line, with the request id) or `text`. One line per request: method, path, route group, status, milliseconds. |
| `PUBLIC_API_METRICS_TOKEN` | none | Enables `GET /metrics` for a scraper sending `Authorization: Bearer <token>` (at least 16 characters). Empty is unset. |
| `PUBLIC_API_OPENAPI_FILE` | none | The contract shown in Swagger UI at `/docs`. Compose mounts `contracts/` at `/contracts`, so `/contracts/sdlc-service.v1.yaml`. With no file there is no docs page; leave it unset where the gateway faces the internet. |

"Required" means there is no default. The gateway does not start without it.

## Allow-list

What a caller may open pull requests in is the **file** minus what it removed through the API. When `PUBLIC_API_REPOSITORIES_FILE` is set, the file is a hard upper bound: a register for a repository it does not list is refused with 403 `repository_not_permitted_by_operator` and changes nothing. Only when no file is set does what a caller registers through the API extend the list.

**The file.** `PUBLIC_API_REPOSITORIES_FILE` points to a JSON file. Each key is a caller id. Each value lists the repositories that caller may open pull requests in.

```json
{"aegis": ["github.com/owner/repo"]}
```

- Each entry is `host/owner/repo`. Write `github.com` for the host. The gateway reads it as the `github` host.
- Matching ignores case.
- The file is read on every request, so a change takes effect without a restart. The gateway only reads it.
- A file that is missing, unreadable or not valid JSON allows nothing (the setting is still on, so nothing can be registered either). The gateway logs an error.

**Changes through the API.** `POST /v1/repositories/register` adds the repository (as `host/owner/name`; a GitLab owner keeps its subgroups) to the caller's list once the SDLC service answers 200, and registering a repository again allows it again. With a file set, the register is refused before it reaches the SDLC service unless the file lists the repository, so it can only put back what a remove took out. `POST /v1/repositories/remove` without an `environment` removes it, even when the file lists it. The gateway keeps these changes in Redis, in two sets per caller (`allow:added:<caller>` and `allow:removed:<caller>`), so they survive a restart as long as Redis's data does (compose runs it with an append-only file). A repository registered this way has the same daily limit as any other (`PUBLIC_API_DAILY_PR_LIMIT`).

## Key rotation

Callers cache the gateway's key set for a few minutes, so a new key is published before it signs anything:

1. Make the new key (below, with another file name) and put its **public** key in a JWKS file: `{"keys": [{"kty": "OKP", "crv": "Ed25519", "x": "...", "kid": "public-api-2"}]}`.
   Set `PUBLIC_API_EXTRA_JWKS_FILE` to it and restart: both keys are published.
2. After the callers' caches have refreshed (an hour is plenty), switch `PUBLIC_API_SIGNING_KEY_FILE` and `PUBLIC_API_SIGNING_KEY_ID`
   to the new key, and put the **old** public key in the extra file, so tokens signed just before the switch still verify.
3. Later, drop the extra file.

## Making a key

Run this from the `gateway` folder, after `pip install -e ".[dev]"`. It writes an unencrypted Ed25519 key in PKCS#8 PEM format to `keys/public-api.pem`.

```bash
mkdir -p keys
python -c "from pathlib import Path; from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as K; from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat; Path('keys/public-api.pem').write_bytes(K.generate().private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))"
```

Keep the key private. The `keys/` folder is git-ignored. The container runs as user 10001, so that user must be able to read the file.

## Run with Docker Compose

```bash
cp .env.example .env
# Set REDIS_PASSWORD in .env to a long random value.
mkdir -p keys
# Make the key (above) and write keys/repositories.json (see above).
docker compose up --build
curl http://127.0.0.1:8080/readyz
```

The last command should print `{"status":"ready"}`.

- Only `127.0.0.1:8080` is published. Redis is reachable only inside the compose network and needs its password.
- Redis keeps an append-only file in the `redis-data` volume. Replay records, counters and allow-list changes survive a restart.
- Both containers have healthchecks; the gateway starts once Redis is healthy, and both restart unless stopped.
- The gateway does not start without its key file.

## On the server (Kubernetes)

The pipeline (`.github/workflows/ci-cd.yml`) publishes the image on every push to `dev` or `SIT` and deploys it with
Helm to the k3s server, in the namespace `sdlc`, next to its own Redis. There the key and the Redis password are not
files: the image's start command, `aegis-vault-start` (`vault-start/`, a copy of aegisrite-service's), reads them from
OCI Vault when the pod starts. Under Docker Compose it does nothing and the gateway starts as above. Setup and settings:
[`.github/deploy/README.md`](../.github/deploy/README.md).

## Run the checks

From the `gateway` folder, with Python 3.12 or later:

```bash
pip install -e ".[dev]"
ruff check src tests
ruff format --check src tests
mypy src tests
pytest -q
```
