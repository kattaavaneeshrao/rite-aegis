# aegisrite-service

The Aegis monorepo: the backend, the console, the decision gate and the modules that plug into them. **Aegis** (formerly
Sentinel) is Rite's operations and self-healing console. The layout follows `aegis-foundation`; the other work is
kept as self-contained modules that the foundation calls or will call.

## The agents and the incident flow (Aegis v2)

Aegis has seven agents. Each is set up in the console under **Agents & AI Models**, where an Admin links an AI model to
every agent that calls one and each environment can pause an agent.

| Agent | What it does | Model |
|---|---|---|
| Detect | Decides whether log signals are a known fault, a new anomaly or noise. Per environment it is off (the rules decide alone), shadow (it decides, recorded beside the rules, which act) or live (its decisions act). A decision with low confidence (`SUSPECTED_CONFIDENCE_BELOW`) opens the incident as Suspected until a person confirms it | yes |
| Diagnose | Runs first on every incident, known fault or not. Explains the cause, investigating with read-only tools (log windows, baselines, similar incidents, the knowledge base, the boxes' probe results, database sessions and slow queries) and citing what it read. Also works out the scope: the boxes the System Map links to the fault, related open incidents, and a suggested merge (shown to people, never applied). People can talk an incident through with it | yes |
| Planning | Reads the diagnosis and answers with one of: an action plan from the actions allowed for the application, "code change needed", or "no plan". It scores how well the plan fits the incident and proposes a tier (auto, approve, or human for "a person should handle it") that can only make the rule's own tier stricter. When a person rejects a plan with an instruction, it plans again with that instruction | yes |
| Verify | After the product reports a fix worked, waits a quiet window and re-checks, in plain code, that the rule has not fired again, the box's probe answers and database figures are back within their baseline. When the fix held, its model drafts a fix record for a person to approve into the knowledge base | yes, for the fix record only |
| Oversight | Watches every decision as it happens. Every minute it reads the decisions recorded since its last look (detections, diagnoses, plans, the gate's last check, approvals and rejections, Verify's results, people taking an incident) and a model reviews each as `ok`, `concern` or `serious`, never in the incident's way. A `serious` review opens a Security finding and a notification. People mark each review agreed or disagreed | yes |
| Audit | Every hour, in plain code, checks that the audit ledger's hash chain is intact. On a schedule (`AUDIT_REVIEW_CRON`, weekly by default) its model also reviews a sample of closed incidents, Detect's dismissals and Oversight's verdicts, and writes a report with findings that people read under Audit Ledger | yes, for the interval review only |
| Assistant | Answers Ask Aegis, writes the System Health commentary and the shift reports | yes |

The Coding agent is being built as a separate SDLC Service, in its own repo (`SDLC-Service`, reached through the SDLC Public API): it turns a code fix a person approved into a
tested GitHub pull request, and stops when CI is green; only people merge. Aegis does not call it yet: an incident that needs a
code change still waits for people in `AWAITING_CODE_FIX`. The plan and progress are in
[project-management/sdlc-service/](project-management/sdlc-service/README.md).

An agent that calls a model but has none linked shows "No AI model" on its card, and its fallback decides or it does nothing
(see the runbook, [docker/README.md](docker/README.md#linking-a-model-to-every-model-agent)).

### What happens to an incident

1. **Detect** reads the signals and decides. A fault opens an incident, or joins one that is already open.
1. The **incident workflow** (a long-lived Temporal workflow) owns the incident from then on: it groups repeats and moves it through its states.
1. **Diagnose** runs. **Planning** waits for it up to `DIAGNOSE_SECONDS`; after that it goes ahead with what it has, the timeline says so, and the diagnosis lands when it is ready.
1. **Planning** proposes a plan, with its fit score and tier.
1. The **decision gate** (OPA) checks it: the kill switch, the environment's mode, a pause, the allowed actions and the action's precondition. This happens again just before an action runs.
1. **Approval**: in Supervised mode every plan waits for a person to approve or reject it; in Autonomous mode only plans that are not in the auto tier do. Nobody approves a plan they asked for, and approving needs a recent sign-in.
1. **Action**: the executor calls the application's Action endpoint with a signed single-use token. The product reports success or failure.
1. **Verify** watches for `VERIFY_WINDOW_SECONDS`. The incident is `VERIFYING`; when no check fails it is `RESOLVED`.
1. A **fix record** is drafted and waits for a person (Catalog, Fix records). Approved, it goes to the knowledge base as a past fix.

Where it can leave that path:
- **A person rejects the plan with an instruction.** Planning plans again with it, and the new plan goes through the gate and approval again. After 3 rounds Planning stops and the incident waits for people. A rejection without an instruction leaves the incident open for people.
- **A code change is needed.** The incident goes to `AWAITING_CODE_FIX` and waits for people, with the note; a `code_fix_needed` message goes out. There is no approval or hand-off for code changes yet.
- **No plan.** For a cause only a person can fix (a credential, configuration or capacity), Planning records why on the timeline (`NO_PLAN`) and proposes nothing to run. A re-plan that has nothing to offer leaves the incident waiting for people.
- **Verify fails.** The first time, the incident is `OPEN` again and goes back to Diagnose with the attempt that did not work, then Planning, the gate and a person. The second time it is `FAILED` and waits for people. Each failure sends a `verify_failed` message.
- **The kill switch or a pause.** The action is held, and checked by the gate again when released.

Around the flow, **Oversight** reviews every one of these decisions and **Audit** keeps the ledger honest: the hourly chain
check and the interval review.

More: [the plan, the status of each package and the API additions](docs/aegis-v2/PLAN.md) (`docs/aegis-v2/`), and
[upgrading an existing install](docs/aegis-v2/UPGRADE.md).

## Repository layout

```
backend/                 THE BACKEND (FastAPI, Python 3.12): API, services, repositories, Temporal workflows,
                         the agents, approvals and the executor. alembic/ migrations, tests/
policies/                the OPA decision gate (Rego) and its generated test matrix, 100% coverage
contracts/               machine-readable contracts (decision gate, action endpoint) that code and tests are checked against
docker/                  everything that runs in Docker
  docker-compose.yml     the Aegis stack: the console (built from aegisrite-web), backend, worker, core (Temporal), OPA, database, Redis, ...
  kb/                    the knowledge service's stack (own compose, own .env): Qdrant, embedding server, ...
  observability/         Loki, Alloy, Prometheus, Tempo and Grafana for development
docs/                    architecture, ADRs, runbooks, the observability guide
project-docs/            feature-by-feature documentation and the delivery plan; project-management/ holds the workflow state
.guidelines/  .specialists/  .agent/    the team's coding standards and agent rules (read these before changing code)

Modules, each with its own tests and README. They are libraries and services the backend can use; none of them is
required to run the Aegis stack:
services/kb/             knowledge service: ingestion, redaction, hybrid retrieval, evaluation (Python, FastAPI).
                         Reusable by any application: models, vector store and storage are chosen from .env
                         (docs/guides/choosing-providers.md)
services/auth/           Microsoft sign-in service: Graph profile and picture, issues the backend's JWT format
(SDLC-Service repo)      the SDLC Service (the Coding agent) lives in its own repo, a sibling checkout; compose profile `sdlc`
                         builds it from SDLC_SERVICE_DIR; Aegis reaches it through the SDLC Public API
sdk/connector/           connector SDK: the contract and runtime for connectors that feed Aegis
connectors/loki-tail/    connector that tails Loki and turns log lines into Aegis signals
schemas/  packs/         the knowledge service's generated API contracts and reference product pack
scripts/                 knowledge pack generator and live smoke test
```

## Run the Aegis stack

```bash
cp .env.example .env        # then set the secrets: nothing has a built-in fallback
make up                     # builds and starts the containers and waits until they are healthy
make ps                     # status, health and the database schema version
make down                   # stop (data is kept); make reset wipes it
```

Details, ports and the container list: [docker/README.md](docker/README.md). The backend is on
http://localhost:8000/docs and the console on http://localhost:5173 with the `.env.example` values.

## Ports used on a developer machine

| Port | What | Where |
|---|---|---|
| 5173 / 8000 | console / backend API | `docker/docker-compose.yml` |
| 5433 / 6380 | database / Redis | `docker/docker-compose.yml` |
| 7233 / 8233 / 8181 | Temporal core / its UI / OPA | `docker/docker-compose.yml` |
| 8010 | knowledge service | `docker/kb` (`AEGIS_KB_PORT`) |
| 3300 / 3110 / 9095 | Grafana / Loki / Prometheus | `docker/observability` |

## Working on it

| Area | Command |
|---|---|
| Backend | `cd backend && make install && make test` (needs the PostgreSQL and Redis from the stack; see [docker/README.md](docker/README.md)) |
| Knowledge-base backfill | `python -m app.cli backfill-kb --reason TEXT [--dry-run] [--limit N]` in the backend container, or `POST /api/v1/knowledge-base:backfill` ([docs/runbooks/knowledge-base-backfill.md](docs/runbooks/knowledge-base-backfill.md)) |
| Decision gate | `make policy-test` |
| Knowledge service | `make kb-help`, `make kb-lint`, `make kb-test` ([services/kb](services/kb/README.md)); `cd services/kb && uv run aegis-kb providers` and `... doctor` for the configured parts |
| Sign-in service | `make auth-test` ([services/auth](services/auth/README.md)) |
| Connector SDK / Loki connector | `make sdk-test` / `make loki-test` |
| Observability stack | `make obs-smoke` with the stack running ([docs/observability.md](docs/observability.md)) |

## CI and CD

One workflow, [`.github/workflows/ci-cd.yml`](.github/workflows/ci-cd.yml). Each area's tests run when its
files change: backend (lint, types, migrations, tests on PostgreSQL and Redis), decision gate,
knowledge service, sign-in service, connectors and observability stack. Every pull request also
checks the Helm chart and builds and scans the images. A push to `dev` or `sit` deploys that environment to
Kubernetes with Helm. The chart, the scripts and the setup guide (GitHub variables and secrets, the
self-hosted runner) are in [`.github/deploy/`](.github/deploy/README.md); every GitHub variable and secret
a deploy needs is listed in [`.github/deploy/SETTINGS.md`](.github/deploy/SETTINGS.md).

## Sign-in

The backend has its own Microsoft Entra sign-in (server-side authorization-code flow with PKCE and session cookies in
Redis: `backend/app/core/oidc.py`). `services/auth` is a different design (the browser signs in, this service
issues a token). Only one of them should be how the console signs people in. That decision is still open; until it is made, the backend flow is the one the TRD describes and `services/auth` stays a standalone module.
