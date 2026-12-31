# Deploying SDLC-Service

SDLC-Service is deployed the same way as Aegis and the SDLC public API (the gateway), on the same k3s server, by this
repository's own pipeline, [`.github/workflows/ci-cd.yml`](../workflows/ci-cd.yml). Two parts:

| Part | Where | What |
|---|---|---|
| The API, the Celery worker and beat, the migrations, Redis | k3s, namespace `sdlc` (shared with the gateway), Helm chart [`helm/sdlc-service`](helm/sdlc-service) | the gateway calls the API at `http://sdlc-api.sdlc.svc.cluster.local:8000` |
| The sandbox: sandboxd and the two egress proxies | Docker on the same server, [`sandbox/`](sandbox) | sandboxd starts a workspace container per work item through the Docker socket; the API and worker reach it at `http://10.42.0.1:17410` (k3s's pod-network address: nothing outside the server can) |

The sandbox runs under Docker on the k3s server by decision (14 December 2026); the socket is root on the server, so
this is exception 6 in aegisrite-service's `.github/deploy/EXCEPTIONS.md`. How it is contained:

- the runner's user (`github-runner`) is **not** in the `docker` group; the pipeline starts the sandbox only through
  `/usr/local/sbin/sdlc-sandbox-deploy` (root-owned, one sudoers rule), which takes nothing from the pipeline but a
  40-character commit SHA (and, on stdin, the job's short-lived registry token, kept in a temporary Docker config it
  removes);
- its compose file, settings and run-image list are root-owned files on the server (`/u01/sdlc-sandbox/`), copies of
  this folder's [`sandbox/compose.yml`](sandbox/compose.yml), [`sandbox.env.example`](sandbox/sandbox.env.example) and
  [`run-images.json`](sandbox/run-images.json), installed by infra; a change to them is installed by infra again;
- sandboxd's port is published on `10.42.0.1` only; its containers drop every capability; the workspace containers sit
  on internal networks with no route out except the allow-list proxies.

| Branch | GitHub environment | Namespace |
|---|---|---|
| `dev` | `dev` | `sdlc` |
| `SIT` | `sit` | to be decided (`K8S_NAMESPACE`) |

## The pipeline

| Event | What happens |
|---|---|
| Pull request, nightly, push to `main` | ruff, mypy, tests, migrations, contract; the sandbox tests against real Docker; vault-start's tests; the chart, settings, sandbox files and workflow checked; five images built and scanned |
| Push to `dev` or `SIT` | the same, then the images go to GitHub's registry: `ghcr.io/<owner>/<this repository, lower case>`, tags `service-`, `workspace-`, `browser-`, `egress-`, `scanner-` + `<commit sha>` or `dev`/`sit`; then the deploy |

The deploy runs only when the repository variable `K8S_DEPLOY_ENABLED` names the environment (e.g. `dev` or
`dev sit`; not set, the images are published and nothing is deployed), the repository variable `K8S_API_CA` is set,
and the GitHub environment has the variables below (otherwise it ends green with a notice). It runs on
this repository's runner on the server (label `aegis-dev`):

1. the sandbox, through `sdlc-sandbox-deploy <sha>` (it goes back to the previous commit if the new one isn't healthy);
2. `helm upgrade --atomic`, signed in with GitHub's own OIDC token; its pre-upgrade Job reads every Vault secret and
   runs the migrations, so a missing secret fails the deploy at once, named;
3. a smoke test from inside the API pod (`/readyz`, which needs the database, and sandboxd's `/healthz`); a failure
   rolls the release back.

## Settings: the GitHub environment's variables

**Settings > Environments > `dev`**: Deployment branches: selected branches, `dev` only. Variables (none secret):

| Variable | Value on `dev` |
|---|---|
| `K8S_NAMESPACE` | `sdlc` |
| `OCI_VAULT_OCID`, `OCI_SECRET_PREFIX`, `OCI_REGION` | the same as Aegis's (one vault, one prefix, one policy) |
| `SDLC_APP_ENV` | `local` (`production` needs https addresses) |
| `SDLC_AEGIS_BASE_URL` | the gateway: `http://public-api.sdlc.svc.cluster.local:8080` |
| `SDLC_AEGIS_AUDIENCE` | `public-api`: the gateway's id (it re-signs every call; the default `aegis` would be refused) |
| `SDLC_DB_HOST`, `SDLC_DB_PORT`, `SDLC_DB_NAME`, `SDLC_DB_USER` | from the DBA; `SDLC_DB_SSLMODE` defaults to `require` |
| `SDLC_GITHUB_APP_ID` | optional: the GitHub App's id; with it the App's key and webhook secret are read from Vault |

Any other setting from `src/aegis_sdlc/core/config.py` may be added as `SDLC_<NAME>` (agent budgets, limits, logs,
`SDLC_SUPERVISOR_AGENT_KEY`, ...). The database URL, Redis URL, keys, tokens, the sandbox's address and the console are
set by the chart or are secrets, and are refused with a message ([`scripts/sdlc_settings.py`](scripts/sdlc_settings.py);
the deploy-check job keeps its lists in step with the service's settings).

**After the first deploy**, register the gateway as the client, once (calls reach the service signed by the gateway, as
`public-api`; without it the service accepts nothing):

```bash
kubectl -n sdlc exec deploy/sdlc-api -c api -- aegis-vault-start sdlc-start client add public-api "Public API" \
  http://public-api.sdlc.svc.cluster.local:8080/v1/client-events http://public-api.sdlc.svc.cluster.local:8080/.well-known/jwks.json
```

`aegis-vault-start sdlc-start` gives the command the same secrets and database address as the pod's own process. The
repositories are not added by hand: an Aegis Admin sets each product's code repository in Aegis's console, and Aegis
registers it here through the gateway (`POST /v1/repositories/register`). Build and test commands, if a repository needs
them, are set the same way with `repo set-build` (README).

**The database** is a schema on the shared RITE PostgreSQL server. The DBA makes the schema (`sdlc_dev`), the login that
owns it, and sets the login's default search path, so the service, Alembic and the LangGraph checkpointer all use it
with no setting of ours:

```sql
CREATE ROLE sdlc_dev LOGIN;
\password sdlc_dev                       -- then straight into Vault as SDLC-DB-PASSWORD
GRANT CONNECT ON DATABASE <database> TO sdlc_dev;
CREATE SCHEMA sdlc_dev AUTHORIZATION sdlc_dev;
ALTER ROLE sdlc_dev IN DATABASE <database> SET search_path = sdlc_dev;   -- the step that makes it work
```

Without the search path the tables go into `public` (or the migrations fail where `public` is locked). Check as the
login, in a new session: `SHOW search_path;` gives `sdlc_dev`.

**Repository variables**: `K8S_API_CA` (turns deploying on) and, if it isn't `https://127.0.0.1:6443`,
`K8S_API_SERVER`: the same values as in the other repositories, printed by aegisrite-service's `make-deployer.sh`.

## Secrets: OCI Vault

In the same vault as Aegis, named `<OCI_SECRET_PREFIX><NAME>`, made in OCI Cloud Shell and piped straight into Vault:

| Name | How to make it |
|---|---|
| `SDLC-DB-PASSWORD` | the DBA, straight into Vault |
| `SDLC-REDIS-PASSWORD` | `openssl rand -hex 32` |
| `SDLC-SIGNING-KEY` | `openssl genpkey -algorithm ed25519` (the whole PEM); the gateway checks its public half |
| `SDLC-SANDBOX-TOKEN` | `openssl rand -hex 32` (the API and sandboxd both read it) |
| `SDLC-GITHUB-APP-KEY` | with the GitHub App only: the App's private key (the whole PEM) |
| `SDLC-GITHUB-WEBHOOK-SECRET` | with the GitHub App only: `openssl rand -hex 32`, also set as the App's webhook secret |

## On the server (infra)

In aegisrite-service's `.github/deploy/SERVER-SETUP.md`: this repository in the sign-in file, its runner (label
`aegis-dev`), `make-deployer.sh sdlc dev` for it, and the sandbox step: Docker, `/u01/sdlc-sandbox/` (root-owned:
`compose.yml`, `sandbox.env`, `run-images.json` from [`sandbox/`](sandbox)), the script and its sudoers rule:

```bash
sudo install -o root -g root -m 0755 sdlc-sandbox-deploy /usr/local/sbin/sdlc-sandbox-deploy
echo 'github-runner ALL=(root) NOPASSWD: /usr/local/sbin/sdlc-sandbox-deploy' | sudo tee /etc/sudoers.d/sdlc-sandbox
sudo chmod 0440 /etc/sudoers.d/sdlc-sandbox && sudo visudo -c
```

## Semgrep and Trivy pilot

The CI image matrix builds the scanner image for use by the SDLC Security Scan stage.
For the pre-PR SDLC stage, install the updated sandbox deploy script on the runner host before
deploying the commit. It pulls the matching scanner image and registers the `scanner` run image
key when the image is available. Set these variables in the pilot GitHub environment and deploy it:

| Variable | Value |
|---|---|
| `SDLC_SCANNER_IMAGE` | `scanner` |
| `SDLC_SCANNER_TOOLS_MODE` | `advisory` |

The stage compares work and base using the same rules and database snapshot. Advisory mode reports
Semgrep and Trivy findings and tool status in the stage result and audit log. The bundled Semgrep rules
cover Python, JavaScript/TypeScript, Java and Go. They check patterns such as dynamic SQL, raw HTML,
weak hashes, shell execution, unsafe deserialization and disabled certificate checks. The legacy
checks still run alongside the new tools in the pilot, including checks the new rules do not cover.
The default Supervisor gates run Security Scan after Dev QA and before review and PR creation.

Trivy's databases are baked into the image at build time.
Refresh the deployed snapshot by running CI-CD for the pilot branch and deploying the newly built
scanner image. The stage marks a vulnerability database older than two days as stale. Keep the
pilot advisory until database refreshes are reliable and coverage has been validated. After that,
`SDLC_SCANNER_TOOLS_MODE=enforce` lets new major or blocker findings drive rework. If the external
scan is unavailable, stale, truncated, or times out, the stage automatically scans with
`python-3.12` and records the reason in its audit entry. A failed fallback produces a stage error.
Scanner image build and publish failures are advisory while piloting, so the other images can
still deploy. Use `off` and set `SDLC_SCANNER_IMAGE=python-3.12` to disable the pilot.
