# Running Aegis on Docker locally

Everything runs in Docker from this one compose file, the console included. Apart from the knowledge base's containers (below the table), these are:

| Container | What it is | Open at |
|---|---|---|
| `aegis-web` | The Aegis console, built from the [aegisrite-web](https://github.com/RiteProductsPlatform/aegisrite-web) repository beside this one (`AEGIS_WEB_DIR`). nginx serves it and forwards `/api` calls to the backend, so the browser talks to one origin | http://localhost:5173 |
| `aegis-backend` | The API (FastAPI, Python 3.12). On start it applies migrations and adds the first Admin if none is active, then serves | http://localhost:8000/docs |
| `aegis-worker` | Same image as the backend. Runs incident workflows, the agents' work (Diagnose, Planning, Verify), approvals and the executor (queues `<product>.incidents` and `<product>.actions`), and the schedules of Oversight and Audit; consumes detections from Kafka | metrics on `localhost:9464` (inside Docker) |
| `aegis-signals` | Same image as the backend. Reads the Loki on each environment's saved System Map (story M-04), redacts the lines, publishes them to Kafka, then maps and checks them (detection plan section 5). It picks up a saved map within `SIGNALS_SOURCES_REFRESH_SECONDS` and makes each registered product's Kafka topics. Its Loki cursors are kept in the `signals_state` volume; it opens the maps' secrets with the key in `.secrets/` | metrics on `localhost:9465` (inside Docker) |
| `aegis-kafka` | Apache Kafka 3.8, one broker in KRaft mode: detections, signals and candidates (detection plan section 5). Topics are created by `aegis-kafka-init`, never on first use | `localhost:9092` |
| `aegis-core` | Core: Temporal `auto-setup` 1.29.7, keeping its data in two databases on the Aegis PostgreSQL | `localhost:7233` (gRPC) |
| `aegis-opa` | The decision gate, `aegis.execution.decide`, loaded from `policies/aegis` | http://localhost:8181/health |
| `aegis-database` | PostgreSQL 16 with pgvector, the database Aegis uses for everything except sign-in sessions | `localhost:5433` |
| `aegis-redis` | Redis 7.2: console sign-in sessions, deleted by Redis itself once they end. Kept on disk, so a restart signs nobody out | `localhost:6380` |

The knowledge base adds `kb-api`, `kb-worker`, `qdrant` and `tei`. One-shots run once and exit:
- `aegis-keygen` creates any missing key in `.secrets/`. It makes the key that signs action tokens and the key that encrypts the System Maps' secrets, and never replaces either. With `APP_ENV=production` it creates nothing and fails if a key is missing, because production keys come from the secret store.
- `aegis-kafka-init` creates the topics.
- `kb-db-init` and `kb-migrate` set up the knowledge base's database.

The ports shown are the `.env.example` values.
- **The two repositories side by side:** clone [aegisrite-web](https://github.com/RiteProductsPlatform/aegisrite-web) next to this repository, or point `AEGIS_WEB_DIR` at it (a path from `docker/`). The old console in `frontend/` is no longer started.
- **External PostgreSQL:** the database can be a server you run elsewhere instead of `aegis-database`: see [docs/external-database.md](../docs/external-database.md) (settings, roles, `make db-init`, the dump and restore scripts in `scripts/db/`, cutover and rollback). The default is unchanged.
- **Database ports:** the database is published on 5433 (`POSTGRES_HOST_PORT`) so it doesn't clash with a PostgreSQL installed on the machine. Inside Docker the backend reaches it on 5432 (`POSTGRES_PORT`).
- **All containers:** every port is bound to `localhost` only, every image is pinned to an exact version, and each container has memory and CPU limits.

`auto-setup` is for local use only, and 1.29.7 is its last release. Staging and production run Core on its own PostgreSQL cluster (TRD 4.2).

## Configuration: one .env file

Every setting (passwords, ports, sign-in mode, connection details) comes from `.env` at the repository root. Nothing has a built-in fallback: if a setting is missing, Docker Compose and the backend refuse to start and name it.

```powershell
Copy-Item .env.example .env      # then adjust the values
```

`.env` is ignored by git; `.env.example` documents every setting.

## Start, stop, reset

Run these from the repository root:

```powershell
make up             # build and start every container, the console included (first run takes a few
                    # minutes); creates any missing key first; waits until healthy, then shows the
                    # database schema version
make ps             # status, health and the database schema version
make logs           # follow the logs
make down           # stop; data is kept
make reset          # stop and delete all data, including the database and Core's history
make config         # show the compose setup with every .env value filled in
make policy-test    # decision-gate tests and the generated matrix, at 100% policy coverage
make keys           # any missing key in .secrets/ (never committed); make up does it too
make set-mode PRODUCT=RITESYNC ENV=DEV MODE=supervised REASON="Approve first" BY=you@rite.digital
                    # set an environment's mode, audited (the console's environment setup does too)
make killswitch ON=true REASON="Drill" BY=you@rite.digital    # break glass; the console has the button
```

Without make: `docker compose --env-file .env -f docker/docker-compose.yml up --build -d --wait`.

### Database migrations

The backend applies all pending migrations (`alembic upgrade head`) every time it starts, before serving the API, so `make up` always leaves the database at the latest schema.
- **Version:** `make up` and `make ps` print it, for example `0009_audit_blocks_immutable (head)`.
- **On failure:** the backend doesn't start, and `make up` stops and shows the backend's recent log.

New migrations are created on the host in `backend/alembic/versions/`; the next `make up` rebuilds the backend image and applies them.

### Product packs

Nothing loads by itself. An application's rules and actions come from a pack file an Admin imports in the console (**Catalog → Import a pack file**, or `make import-pack`), or that the Admin writes in the Catalog. From then on the database holds them and the Catalog edits them:
- **The pack file** (`<PRODUCT>.aegis-pack.json`, format `aegis-pack/1`) holds the application's faults with their `detection` blocks (decision G5; each is a rule, its catalog severity the rule's priority), its actions, and optionally its log mapping and freshness schedule. RiteSync's is `backend/packs/ritesync/RITESYNC.aegis-pack.json`, written from its sources by `make export-pack PRODUCT=RITESYNC`.
- **An import** adds and updates rules and actions by code, after showing what would change; it disables nothing.
- **U01 and U02**, the platform's unclassified-anomaly and storm rules, come with every application when it is registered.
- **The log mapping** (where a line's level, component, table and request id come from) and **the freshness schedule** (the tables it loads on a schedule) are under **Catalog → Log mapping** and **Freshness**. Until an application has a log mapping its logs aren't read; the signals service rebuilds within `SIGNALS_SOURCES_REFRESH_SECONDS` of a change.
- **Knowledge** (the runbooks and manuals the agents search) is under **Catalog → Knowledge**: an Admin adds documents to the knowledge base or removes them there. A pack import, and each rule saved in the Catalog, sends its fault documents to the knowledge base too; if it's down the console says so, and the catalog is saved anyway.

An invalid file is refused with the item and field named. The signals service reloads rules every `SIGNALS_RULES_REFRESH_SECONDS`, so an import or an edit takes effect without restarting it.

## Try it

Open http://localhost:5173 and sign in as the first Admin: `ADMIN_EMAIL` with `ADMIN_INITIAL_PASSWORD` from `.env`. That password works once; choose your own when asked. Signing in with Microsoft as well is in the [sign-in guide](../docs/guides/sign-in-setup.md).

Nothing else is set up in advance: an Admin sets everything up in the console.
1. **Add the people** who will use Aegis under **People**, with their roles, and hand each their one-time link to choose a password.
1. **Register the application:** **Applications & Environments → Monitor another application**, e.g. `RITESYNC`, "RiteSync". The worker restarts itself within half a minute to pick it up.
1. **Import its pack** under **Catalog → Import a pack file** (RiteSync's is `backend/packs/ritesync/RITESYNC.aegis-pack.json`), or write its rules and actions there.
2. **Add its environments** on the same page, and draw each one's **System Map**. The Loki box is where its logs are read from; the Action endpoint box is where approved fixes are sent.
3. **Allow its actions** under **Governance**. A new application allows none.
4. **Set up an AI model** under **Agents & AI Models** and link it to every agent that calls one ([below](#linking-a-model-to-every-model-agent)). Without one, an agent's fallback decides and no commentary or report is written.

From then on, Aegis works on what it reads. A fault in the environment's logs that a rule describes opens an incident within seconds:
- in Shadow, its page shows what Aegis would have run, and why;
- in Supervised (a new environment's mode), each fix waits for a person's approval under **Approvals**. Approved, Aegis checks again and calls the Action endpoint with a signed single-use token. When the application reports success the incident is **Verifying**: Verify watches for `VERIFY_WINDOW_SECONDS` and the incident is **Resolved** only if the fix held;
- Autonomous needs an Action endpoint on the map, since auto-tier fixes then run without a person.

The kill switch is in the header.

## The agents' settings

The agents' timings and limits are in `.env` (all in `.env.example`, with a comment each). The defaults suit a local stack.

| Setting | Default | What it does |
|---|---|---|
| `DIAGNOSE_SECONDS` | 90 (1 to 300) | How long Planning waits for Diagnose. After that Planning goes ahead with what it has, the timeline says so, and the diagnosis lands when ready |
| `SOLUTION_BUDGET_SECONDS` | 90 (1 to 120) | The budget of Diagnose's own work on an incident |
| `REMEDIATION_FIT_SECONDS` | 20 (at most 20) | How long Planning's model may take to plan and say whether it fits (Qwen on the DGX needs about 20 s once the context grows); on a timeout there is no plan and the reason says "Planning timed out after 20 s" |
| `VERIFY_WINDOW_SECONDS` | 600 (1 to 3600) | The quiet window Verify watches after the product reports a fix worked. Read when each verification starts |
| `VERIFY_MODEL_SECONDS` | 30 (1 to 120) | How long Verify's model may take to draft the fix record; then it is drafted from the incident's own data |
| `OVERSIGHT_REVIEWS_PER_HOUR` | 120 (1 to 10000) | The most reviews Oversight makes an hour, spread evenly over the hour's minute passes (120 is 2 a minute; a pass makes at most the cap divided by 60, rounded up). The rest wait in its backlog, oldest first |
| `OVERSIGHT_REVIEW_SECONDS` | 45 (1 to 120) | The budget of one review's model call |
| `AUDIT_REVIEW_CRON` | `0 6 * * 1` | When Audit's interval review runs, in India time (`Asia/Kolkata`): Monday 06:00 |
| `AUDIT_REVIEW_SAMPLE` | 20 (1 to 100) | The most closed incidents one review samples |
| `APPROVAL_ROLES` | every role | Who may approve or reject a plan or a fix record, and mark an Oversight review |
| `SDLC_INBOUND_JWKS_URL` | `http://sdlc-api:8000/.well-known/jwks.json` | Where Aegis fetches the SDLC service's public keys, to check the token on each of its calls (model calls, work context, approval check). `https` is required in production. `SDLC_INBOUND_ISSUER` (default `SDLC_SERVICE_ID`), `SDLC_INBOUND_AUDIENCE` (default `SDLC_CLIENT_ID`), `SDLC_INBOUND_SKEW_SECONDS` (30), `SDLC_INBOUND_MAX_LIFETIME_SECONDS` (60), `SDLC_INBOUND_JWKS_CACHE_SECONDS` (300) and `SDLC_INBOUND_MAX_BODY_BYTES` (2 MiB) tune the check |
| `SDLC_LLM_CALLS_PER_MINUTE` | 60 (1 to 10000) | The model calls the SDLC service may make for each of its four agents in a minute; more get 429 with `Retry-After` |
| `CONSOLE_BASE_URL` | empty | The address behind the "Open in Aegis" link in Teams cards and emails |
| `SMTP_HOST`, `SMTP_PORT` (587), `SMTP_SECURITY` (`STARTTLS`, `TLS` or `None`), `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_RECIPIENTS` | empty | The email channel, next to Teams: the mail server, the From address, and the addresses told about every event (comma-separated). An Admin sets the same in the console (Settings, Notifications), which wins over these. Empty `SMTP_HOST` or `SMTP_FROM`: off. Never commit a real `SMTP_PASSWORD` |

- **Schedules.** The worker creates the `oversight-review` schedule (every minute), the `audit-review` schedule
  (`AUDIT_REVIEW_CRON`) and the hourly ledger check when it starts, if they do not exist yet. A changed
  `AUDIT_REVIEW_CRON` is read only when the schedule is created, so delete the schedule once
  (`temporal schedule delete --schedule-id audit-review`, against Core on `localhost:7233`); the worker makes it again on its
  next start. An Admin can also run a review at once under **Audit Ledger → Interval reviews**.
- **Pausing.** An agent paused in an environment stops there. Oversight reviews nothing and keeps its backlog. Verify holds
  its verdict (the window runs on and the checks are asked for again every minute) and drafts the fix record from the
  incident's data. Audit skips the ledger check.

## Linking a model to every model agent

An AI model is added once, under **Agents & AI Models → AI Models** (each is tested before it is saved), and then linked to
each agent that calls one. Seven agents do:

| Agent | With no model linked |
|---|---|
| Detect | the rules decide alone |
| Diagnose | the catalog's workaround and plan are shown, marked "AI explanation unavailable" |
| Planning | proposes the fault's own plan, unscored |
| Verify | the checks still run; the fix record is drafted from the incident's own data (`drafted_by: "fallback"`) |
| Oversight | nothing is reviewed, and the backlog is kept until a model is linked |
| Audit | the hourly ledger check still runs; the interval report is `partial` (only what code counted) |
| Assistant | no commentary or shift report is written |

On each agent's card choose the model (an Admin with a recent sign-in; it takes effect within seconds), or
`POST /api/v1/agents/{key}:set-model` with `{"model_id", "reason"}`. A card with a model slot and no model says "No AI model".
Verify and Audit have none on a new install; link each
on the Agents page (an upgraded install keeps the link Oversight already had). One model can serve all
seven. Oversight and Audit's interval review make the most calls; `OVERSIGHT_REVIEWS_PER_HOUR` caps the first.

## Who is told: Teams and Email

The System Map's Teams and Email boxes are told about four more things besides incidents and approvals, so people hear about
what the agents cannot finish. The runbook has the full table, the box settings and how retries work
([who to tell](../docs/runbooks/adding-an-application.md#who-to-tell-teams-and-email-boxes)).

| Kind | When | Held back by the box's minimum priority |
|---|---|---|
| `code_fix_needed` | Planning says a code change is needed (the incident is `AWAITING_CODE_FIX`) | no |
| `verify_failed` | A verification failed: Aegis tries again, or gives up and waits for people | yes |
| `fix_record_pending` | A fix record is drafted and waits for approval | yes |
| `oversight_serious` | Oversight reviewed a decision and called it serious | no |

## SDLC Service

The Coding agent: it turns a code fix a person approved in Aegis into a tested GitHub pull request (plan:
[project-management/sdlc-service/](../project-management/sdlc-service/README.md), contract:
[contracts/sdlc-service.v1.yaml](../contracts/sdlc-service.v1.yaml)). It is a separate component with its own repo (`SDLC-Service`), not part of this one. The compose profile
`sdlc` builds it from a sibling checkout: `SDLC_SERVICE_DIR` (default `../../SDLC-Service`, relative to `docker/`, so
`SDLC-Service` sits next to `aegisrite-service`) must point at that checkout before `make sdlc-up`. `make up` neither builds nor
starts it. Aegis reaches it through the SDLC Public API.

```
# 1. in .env (the block at the end of .env.example): choose SDLC_DB_PASSWORD, SDLC_SANDBOX_TOKEN (16+ characters) and
#    SDLC_REDIS_PASSWORD (the service's own Redis; a different value from REDIS_PASSWORD)
make up          # Aegis first
make sdlc-up     # DEVELOPMENT: Aegis and the service call each other directly (docker-compose.sdlc-direct.yml)
make sdlc-gateway-up  # SAFE: the service is on its own network; Aegis reaches it only through the Public API gateway
# follow the logs with make sdlc-logs; stop with make sdlc-down
```

| Container | Role |
|---|---|
| `aegis-sdlc-db-init` (one-shot) | creates the database `SDLC_DB_NAME` (default `aegis_sdlc`) and the role `aegis_sdlc` on Aegis's PostgreSQL. The role owns that database only: not a superuser, no access to Aegis's, Core's or kb's data |
| `aegis-sdlc-keygen` (one-shot) | creates `.secrets/sdlc/sdlc-signing.pem` (Ed25519) if missing, never replaces it; with `SDLC_APP_ENV=production` it creates nothing and fails if the key is missing |
| `aegis-sdlc-redis-init` (one-shot) | gives the Redis below its data volume and, the first time, makes its TLS certificate (ten years) and the CA the clients check it with |
| `aegis-sdlc-redis` | the service's own Redis (queue and results, and the gateway's replay and counter keys), TLS only, `SDLC_REDIS_PASSWORD`, its own volume, no published port. Aegis's Redis is not shared with it |
| `aegis-sdlc-migrate`, `aegis-sdlc-register` (one-shots) | apply the schema; register the Public API gateway as the service's client (its events URL and key-set URL). With `docker-compose.sdlc-direct.yml` (`make sdlc-up`) they register Aegis instead |
| `aegis-sdlc-api` | the signed API and `/.well-known/jwks.json`, http://localhost:8020 (`SDLC_HOST_PORT`) |
| `aegis-sdlc-worker`, `aegis-sdlc-beat` | Celery: runs the stages; schedules timeouts, reminders and the event outbox sweep (their Redis database is `SDLC_REDIS_DB`, default 1, on `sdlc-redis`) |
| `aegis-sdlc-sandboxd` | the only process that starts containers for the code being changed; owns the Docker socket |
| `aegis-sdlc-egress-ws`, `aegis-sdlc-egress-deps` | the two allow-list proxies (Squid) |
| `aegis-sdlc-workspace-image` (one-shot) | builds the `sdlc-workspace:local` image sandboxd starts workspaces from |

Every long-running service has a memory limit, a healthcheck and `restart: unless-stopped`, drops all capabilities and sets
`no-new-privileges`. The sandbox containers sandboxd starts are limited by it (3 GB, 2 CPUs and 512 pids each; up to
`SDLC_SANDBOX_MAX_WORKSPACES`, default 10), so size the machine for the workspaces you allow.

### The Docker socket and its proxy

Of the SDLC services only `sdlc-docker-proxy` mounts `/var/run/docker.sock` (read-only). It is
[tecnativa/docker-socket-proxy](https://github.com/Tecnativa/docker-socket-proxy) pinned by tag and digest, runs as root inside
its own container (the socket is `root:root 660` on Docker Desktop, so nothing else could read it), drops all capabilities, sets
`no-new-privileges`, publishes **no port** and joins one network, `sdlc-docker` (`internal: true`), shared with sandboxd only.
`sdlc-sandboxd` has no socket and no extra group: it runs as the image's user `10001` and reaches Docker at
`DOCKER_HOST=tcp://sdlc-docker-proxy:2375`. The same setup works on Linux and on Docker Desktop, so there is no group to set.

The proxy lets through only the API sections sandboxd calls (`src/aegis_sdlc/sandbox/docker_ops.py` in the SDLC-Service repo): `_ping`,
containers (create, start, inspect, list, wait, logs, delete), exec (create, start with the upgraded stream, inspect), images
(inspect, pull), networks (inspect, create) and volumes (inspect, create, list, delete), with POST and DELETE on. Info, events,
build, commit, auth, secrets, configs, services, swarm, nodes, tasks, plugins, system, distribution and session are refused.
It is not `read_only` because it writes its haproxy configuration into its own image at start.

Audit (2026): `docker_ops.py` is the only Docker client in the SDLC service, and every section enabled above is one it calls
(`_ping`; containers create, start, inspect, list, kill, logs, delete; exec; images inspect and pull; networks inspect, and create only
when one is missing, which compose already prevents; volumes inspect, create, list, delete). Nothing enabled is unused, and all other
sections are off. When `docker_ops.py` changes, re-do this list and turn off what it no longer calls.

**What the proxy does not do:** it filters by section and method, not by request body. Whoever controls sandboxd could still ask
for a privileged container or a host mount. The defences against that stay where they were: sandboxd listens on the control
network only, behind `SDLC_SANDBOX_TOKEN`, and every container spec is fixed in code (`sandbox/specs.py`); callers choose an image
key and argv, never mounts, networks or privileges.

**Remaining risk.** `POST` has to stay on (containers, volumes and exec are created with it), and the proxy cannot tell a harmless
POST from `POST /containers/create` with `"Privileged": true` or a bind mount of `/`. So whoever can send requests to the proxy, or
makes sandboxd send them, can become root on the Docker host. The proxy only shrinks the reachable API (no build, swarm, secrets,
plugins, system, events, info). The stronger options, for any host that runs anything else of value: run the sandbox's Docker daemon
rootless (`dockerd-rootless`, so "root" in a container is an unprivileged user on the host) or on a separate VM or machine that holds
nothing else, and set the proxy's socket mount (or sandboxd's `DOCKER_HOST`) to that daemon. Do not share that daemon with other
tenants either: the proxy lists and deletes containers and volumes by the `sdlc.managed` label, but its API sections cover all of them.

`docker-compose.sandbox-test.yml` in the SDLC-Service repo (development and CI only) still mounts the socket into its own sandboxd with
`group_add: ["0"]`; never copy that into a deployment.

### Networks

| Network | Route out | Who joins |
|---|---|---|
| `default` | yes | Aegis (its containers, its Redis, the database) and the gateway. The SDLC services are **not** on it |
| `sdlc-net` | yes (GitHub, an external PostgreSQL) | the service's api, worker, beat and one-shots, `sdlc-redis`, the database (it is on `default` too) and the gateway (also on `default`: the only way between Aegis and the service) |
| `sdlc-control` | **none** (`internal`) | worker and sandboxd only |
| `sdlc-sb-ws` | **none** (`internal`) | the workspace containers sandboxd starts, and the `ws` proxy |
| `sdlc-sb-deps` | **none** (`internal`) | the install containers, and the `deps` proxy |
| `sdlc-outbound` | yes | the two proxies only |

Because the SDLC services are not on `default`, the Aegis backend cannot reach `sdlc-api` or `sdlc-redis` by name: with the gateway it
reaches only `sdlc-public-api`. The direct overlay (`make sdlc-up`) puts them on `default` again, for a laptop without the gateway only.

The test-runner containers have `network_mode: none`. Only the two proxies reach the internet, each with a domain allow-list for
`CONNECT :443` (plain HTTP is refused): `ws` allows GitHub (`github.com`, `api.github.com`, `codeload.github.com`,
`objects.githubusercontent.com`), `deps` allows the package mirrors (PyPI, npm, Maven Central, Gradle, the Go proxy). The lists are
`images/egress/allow-ws.txt` and `allow-deps.txt` in the SDLC-Service repo, baked into the proxy image: edit, then `make sdlc-up` rebuilds it.
A dependency's install script can still send source to an allowed registry; in production use an internal read-only mirror. The
network names are fixed (sandboxd attaches by name), so two stacks (`STACK=`) cannot run the service side by side.

### Keys, URLs and audiences

Each side publishes an Ed25519 key set and checks the other's. Tokens live at most 60 s, are single use and bind the request body.

| | Aegis to the service | the service to Aegis |
|---|---|---|
| Key set | `SDLC_INBOUND_JWKS_URL` (`http://sdlc-api:8000/.well-known/jwks.json`), read by Aegis | `SDLC_AEGIS_JWKS_URL` (`http://backend:8000/.well-known/jwks.json`), stored with the client by `sdlc-register`, read by the service |
| Calls | `SDLC_SERVICE_URL` (`http://sdlc-api:8000`) | events to `SDLC_AEGIS_WEBHOOK_URL`; the approval check, work context and LLM gateway under `SDLC_AEGIS_BASE_URL` |
| `iss` / `aud` | `SDLC_CLIENT_ID` (`aegis`) / `SDLC_SERVICE_ID` (`aegis-sdlc`) | `SDLC_SERVICE_ID` / `SDLC_AEGIS_AUDIENCE` (compose sets it from `SDLC_CLIENT_ID`; it is the `aud` of every call to Aegis: approval check, work context, LLM gateway) |

#### Through the Public API gateway (SDLC v5)

In v5 the service is reached only through the Public API gateway (repo `SDLC---PublicAPI`, `gateway/README.md`). The gateway
checks each signature and re-signs with its own key (`iss` `public-api`), both ways, and publishes `/.well-known/jwks.json`.
Aegis needs only settings, and each is independent of the others (the issuer accepted on inbound tokens is not tied to the
outbound audience):

| Setting | With the gateway | Meaning |
|---|---|---|
| `SDLC_SERVICE_URL` | `http://sdlc-public-api:8080` | where Aegis sends its calls |
| `SDLC_SERVICE_ID` | `public-api` | the `aud` of the tokens Aegis signs |
| `SDLC_CLIENT_ID` | `aegis` | Aegis's `iss` (the gateway's `PUBLIC_API_AEGIS_CLIENT_ID`) and the `aud` it requires inbound |
| `SDLC_INBOUND_JWKS_URL` | `http://sdlc-public-api:8080/.well-known/jwks.json` | the gateway's key set, to check what it sends |
| `SDLC_INBOUND_ISSUER` | `public-api` | the `iss` accepted inbound (default `SDLC_SERVICE_ID`) |

The compose service `sdlc-public-api` (profile `sdlc-gateway`, not started by default) runs the gateway on `${SDLC_PUBLIC_API_HOST_PORT:-8080}`,
using the service's Redis, `sdlc-redis` (database `SDLC_PUBLIC_API_REDIS_DB`, default 2), not Aegis's. Before starting it put its key in `.secrets/public-api/public-api.pem`
(readable by user 10001) and the allow-list in `.secrets/public-api/repositories.json`; point the gateway's SDLC side at the service
(`PUBLIC_API_SDLC_BASE_URL`, `PUBLIC_API_SDLC_JWKS_URL`, `PUBLIC_API_SDLC_SERVICE_ID`, default `http://sdlc-api:8000` and so on) and the
service calls the gateway instead of Aegis by default (`SDLC_VIA_GATEWAY_URL`, default `http://sdlc-public-api:8080`; audience
`SDLC_PUBLIC_API_SERVICE_ID`, default `public-api`). `SDLC_AEGIS_BASE_URL`, `SDLC_AEGIS_JWKS_URL` and `SDLC_AEGIS_WEBHOOK_URL` in `.env` are where the
**gateway** finds Aegis (and, with the direct overlay, where the service does). `repositories.json` is the upper bound: the gateway refuses to
register a repository it does not list. Start it with `make sdlc-gateway-up`.

`sdlc-register` adds the client once (the gateway; Aegis is not a client of the service) and never changes it. **Moving an existing stack
from the direct wiring:** the `aegis` client row stays in the service's database and keeps accepting Aegis's tokens, so a service that can
be reached directly can still be called around the gateway. Delete it once the gateway is in use
(`docker exec aegis-database psql -U aegis_sdlc aegis_sdlc -c "DELETE FROM clients WHERE id='aegis'"`, after stopping the service's workers), and
use a new `SDLC_REDIS_PASSWORD` (the old queue on Aegis's Redis database 1 and 2 can be flushed there). To change a URL later, update the `clients` row in the service's
database. The service's key is in `.secrets/sdlc/` (mounted read-only into the service only: it never sees Aegis's own keys).
Rotating it means a new `kid` (`SDLC_SIGNING_KEY_ID`).

`sdlc-redis` accepts TLS connections only. The first start after an upgrade makes its certificate and keeps its data; the service and the
gateway must restart with it, which `make sdlc-up` / `make sdlc-gateway-up` do. To replace the certificate: `make sdlc-down`, remove the
stopped containers (`docker rm aegis-sdlc-redis aegis-sdlc-redis-init` and the SDLC containers that use it), then the volumes ending in
`sdlc_redis_tls` and `sdlc_redis_ca` (never `sdlc_redis_data`), and start again.

The run images (Python, Node, Maven, Gradle, Go) are pinned in `docker/sdlc/sandbox-images.json`; Docker pulls each on first
use, which takes minutes. What sandboxd creates carries the label `sdlc.managed=true` and is not compose's: list it with
`docker ps -a --filter label=sdlc.managed=true` and remove those containers and the `sdlc-*` volumes yourself when you retire the service.

## Upgrading an existing install

Moving a stack that runs `main` to Aegis v2 is short: back up the database, deploy, and let the backend migrate. The steps,
what changes for people and how to roll back are in [docs/aegis-v2/UPGRADE.md](../docs/aegis-v2/UPGRADE.md). In brief:
- Migrations `0051` to `0057` run on start, like every migration. They rename the agents, add Verify and Audit, and add the
  tables for diagnosis scope, planning rounds, verifications, fix records, Oversight reviews and Audit reports. History stays readable.
- **Take a database backup first.** It holds Core's workflow state too (the `temporal` and `temporal_visibility` databases):
  `docker exec aegis-database pg_dumpall -U aegis > aegis-backup.sql` (the user is `POSTGRES_USER`).
- Incidents that are running continue. The changes to the incident workflow are behind `workflow.patched`, so a workflow
  already in flight replays the steps it took as they ran, and the steps it reaches after the upgrade use the new flow
  (an old incident whose fix is approved after the upgrade goes through Verify).
- Link a model to Verify and Audit (see above).

## Updating the server from released images

CI builds the images (`.github/workflows/release.yml`; the console's own repository does the same) and pushes them to
`ghcr.io/riteproductsplatform/<repo>/<image>`, tagged with the commit SHA, the branch (`aegis-v2`) and, for `v*` tags, the tag.
The server pulls them; it builds nothing. The same compose file builds locally when `AEGIS_IMAGE_TAG` is unset.

Once, by DevOps: create a GitHub token with only `read:packages` (a fine-grained or classic token owned by a service account
that can read both repositories' packages), then on the server:

```
echo "$GHCR_READ_TOKEN" | docker login ghcr.io -u <github-user> --password-stdin
# add to .env (registry values end with a slash):
#   AEGIS_IMAGE_REGISTRY=ghcr.io/riteproductsplatform/aegisrite-service/
#   AEGIS_WEB_IMAGE_REGISTRY=ghcr.io/riteproductsplatform/aegisrite-web/
```

Each update:

```
git pull                                   # or copy only scripts/update-from-images.sh and docker/docker-compose.yml
scripts/update-from-images.sh aegis-v2     # a branch, a v* tag, or a commit SHA (the console's SHA differs: pass it second)
scripts/update-from-images.sh <service-sha> <web-sha>
```

It refuses to run unless the `aegis_database_data` volume, `.secrets/` and `.env` exist; backs up the database
(`pg_dumpall`), `.env` and `.secrets/` to `backups/<timestamp>/`; pulls; runs `docker compose up -d --no-build` (never `down`,
never `-v`); lets the backend apply its migrations; waits for healthy; prints fingerprints before and after (images, schema
version, table and row counts, database size, hashes of the keys and `.env`) and the one-line rollback command with the
previous tags. The tags are written into `.env`, so a reboot keeps the same images. Rolling back changes images only, not the
schema; restore the dump if a migration must be undone (docs/aegis-v2/UPGRADE.md). SDLC-profile images still build locally.

## Optional extras

| Profile | Adds | Open at |
|---|---|---|
| `make up PROFILE=tools` | `aegis-core-ui`: Core's web UI (`temporalio/ui:2.54.1`), to see incident workflows; `aegis-kafka-ui`: topics and messages | http://localhost:8233, http://localhost:8080 |
| `make sdlc-up` (profile `sdlc`) | the SDLC service: api, worker, beat, sandboxd and two egress proxies ([above](#sdlc-service)) | http://localhost:8020 (`SDLC_HOST_PORT`) |

## An application's logs

Aegis reads an application's logs from the Loki on its server; the application itself does not run here. As an Admin:

1. Register the application, add its environment and import its pack ([adding an application](../docs/runbooks/adding-an-application.md), steps 1-3).
2. Governance > Plain-http hosts: add the Loki's host if its address is plain http.
3. The environment's System Map: add a Loki box with the server's Loki address and a selector such as
   `{job="rite-sync", env="dev"}`. Test it, save the map.

### Behind nginx on a host (https://aegis.rite.digital)

`docker/nginx/aegis.rite.digital.conf` is the host-level reverse proxy: HTTPS (the wildcard certificate the chatbot site
uses), HTTP redirected to HTTPS, and one upstream, the console container on `127.0.0.1:5173`, whose own nginx serves the
app and forwards `/api` to the backend. "Ask Aegis" answers line by line, so the file turns buffering off for
`/api/v1/ask/stream`. Install it with `sudo cp docker/nginx/aegis.rite.digital.conf /etc/nginx/conf.d/` and
`sudo nginx -t && sudo systemctl reload nginx`. It was tested with nginx 1.27 against the running console: the page, the
API, HTTPS sign-in (the session cookie is `Secure`) and a streamed answer all pass through it.

### The local log stack (optional)

`make obs-up` starts a Loki, Alloy, Prometheus, Tempo and Grafana on this machine ([docs/observability.md](../docs/observability.md)), to try
the log path without a server. In the Loki box use `http://loki:3100`, and add `loki` under Governance > Plain-http hosts.

**Who can reach the local Loki.** It has no login, so the network is the access control. It is published on `127.0.0.1` for you only, never on the
Docker bridge address. Besides the observability project's private network it joins `aegis-loki` (fixed name), and only the containers that
need Loki join that: the Aegis backend, worker and signals. Alloy and Grafana reach it on the project's own network. **To let another local
stack (a test app) read or write Loki**, add this to its compose file, and only to the services that need it (everything on the
network has full access to the logs):

```yaml
services:
  my-service:
    networks: [default, aegis-loki]
networks:
  aegis-loki:
    external: true
    name: aegis-loki   # Loki is then http://loki:3100
```

Basic auth through a proxy was not added: network isolation covers the local use, and a shared or production Loki should sit behind the platform
team's own auth (the Loki box supports a bearer or basic login). Docker Desktop: `host.docker.internal:3110` still works from containers through the
127.0.0.1 publish, but use `loki` so Linux and Desktop behave the same. An existing System Map box that points at `host.docker.internal:3110`
must be changed to `http://loki:3100` on Linux (and the host added to Governance > Plain-http hosts).

`docker/observability/.env` (created from the example on the first run) decides where Alloy ships: by default to the
local Loki, with `AEGIS_ENV=LOCAL_STACK`. Set `LOKI_URL` there to ship to another Loki. Nothing goes to the shared DEV
Loki unless you set it.

Alloy also tails the history of
containers that have been up a while; Loki rejects lines older than 7 days (an "entry has timestamp too old" error in
Alloy's log), which is harmless.

