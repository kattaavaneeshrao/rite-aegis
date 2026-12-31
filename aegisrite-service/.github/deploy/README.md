# Deploying Aegis to Kubernetes

`.github/workflows/ci-cd.yml` tests every change. On a push to `dev` or `sit` it also pushes the
images to GitHub's container registry (GHCR) and deploys that environment with the Helm chart in this folder. Every
GitHub variable and secret it needs is listed in **[SETTINGS.md](SETTINGS.md)**.

| Branch | GitHub Environment | Namespace | Values file |
|---|---|---|---|
| `dev` | `dev` | `aegisrite` (shared with the console, aegisrite-web) | `helm/aegisrite/values-dev.yaml` |
| `sit` | `sit` | to be decided (another server); `K8S_NAMESPACE` | `helm/aegisrite/values-sit.yaml` |

**Actions > CI-CD > Run workflow** on `dev` or `sit` redeploys that branch to its own
environment. On any other branch it runs the checks only.

The web console (aegisrite-web) and the SDLC services (aegis-sdlc-service, aegis-sdlc-publicapi) are
deployed by their own repositories' pipelines, not this one.

**Until dev and sit are live, merges into `main` still deploy to the server as before**, with
`.github/workflows/server-deploy.yml` (the SSH `docker compose` deploy that `main` had). Retire it
by deleting it once the Kubernetes environments carry the load.

## How a run works

1. **Checks.** The tests, `deploy-check` (chart, settings list, workflow syntax) and `images`
   (builds `backend` and `kb` and scans them with Trivy) all pass. That is `ci-ok`. A HIGH or
   CRITICAL finding with a fix available fails the run. The nightly run builds and scans too, so
   newly published vulnerabilities show up.
2. **`publish`** (every push to `dev` or `sit`, after `ci-ok`). Pushes `ghcr.io/<owner>/aegisrite-service`
   with the tags `backend-<sha>` and `kb-<sha>`, plus `backend-<env>` and `kb-<env>`. It runs on
   GitHub's runners with that job's own `GITHUB_TOKEN`: there is no registry account or token to
   keep. The package is private, linked to this repository; the newest 200 versions are kept.
   It runs whether or not the server is ready, so the registry is in use before the first deploy.
   `deploy` runs only when the repository variable `K8S_DEPLOY_ENABLED` names the environment
   (`dev`, `sit` or `dev sit`), the server is set up and the environment's own settings are in.
   Otherwise a push to `dev` or `sit` tests, scans and publishes the images, and ends green with a
   notice saying why it didn't deploy ([SETTINGS.md](SETTINGS.md)).
3. **`deploy`** runs on the self-hosted runner, inside the GitHub Environment `dev` or `sit`:
   1. **Cluster access.** It signs in with GitHub's own short-lived identity token for this job
      (OIDC), which k3s trusts only for this repository's jobs in the `dev` and `sit` environments
      ([k3s/authentication-config.yaml](k3s/authentication-config.yaml)) and lets manage only that
      environment's namespace. No cluster login is stored anywhere, so none expires or needs renewing.
   2. **Settings.** `scripts/aegis_env.py render` checks this environment's variables against
      `.env.example`. If any are missing it stops and lists them all, before changing anything.
      No password, token or key passes through the job: the pods read them from OCI Vault
      ([SETTINGS.md](SETTINGS.md), section 2).
   3. **Helm.** `helm upgrade --install --atomic` with the commit's images. The settings go into
      the release as values, so their ConfigMaps are part of it. If any pod doesn't become healthy
      within `HELM_TIMEOUT` (a secret missing from Vault stops its pod), Helm rolls back the pods
      *and* the settings together.
   4. **Smoke test.** From inside the backend pod: the backend's `/health`, OPA's `/health` and
      kb-api's `/healthz`. If one fails, the release is rolled back to the previous one.

Only a pull request's older run is cancelled by a newer one. A deploy is never stopped half-way,
which would leave Helm's release locked.

**Rolling back:** `helm -n aegisrite rollback aegis` restores the previous release's images *and*
settings. Re-running the `deploy` job of an earlier run deploys that run's commit, but with the
environment's variables as they are **now**, not as they were then. Secrets are always Vault's
current versions.

## Security model

Read this before setting up the runner.

- **A pull request can run code on the runner.** On a pull request, GitHub runs the workflow file
  from the pull request's own branch. Anyone who can push a branch to this repository could add a
  job with `runs-on: aegis-dev`. GitHub settings can't prevent that, so the runner is set up so
  that such a job gains as little as possible:
  - **No credentials on the runner machine.** No `~/.kube/config` and no cloud or registry logins.
    There is no stored cluster login at all: a deploy signs in with GitHub's OIDC token, which only
    a job in the `dev` or `sit` environment gets. The runner's user can't reach the server's
    metadata service either (nftables), so it can't sign in to OCI Vault as the server.
  - **The runner runs as its own unprivileged user**, with no `sudo`, not in the `docker` group,
    and no access to other users' files.
  - **The runner is registered to this repository only** (not to the organisation), by infra, once,
    with GitHub's one-hour registration token: no GitHub token is kept on the server.
  - **It is not single-use.** It stays registered and runs job after job as the same user, so a
    pull request's job could leave a process behind that waits for the next deploy. What limits
    that: only people with write access can open such a job; the deploy job downloads `helm` and
    `kubectl` itself, checked against their published SHA-256, never from the tool cache; and the
    cluster sign-in it could borrow manages one namespace only. For more,
    `scripts/single-use-runner.sh` gives every job a fresh runner and wipes the user in between
    (it needs a token that can register runners kept on the server).
- **The environments, and with them the cluster sign-in, are released only to their own
  branch.** In **Settings > Environments**, `dev` allows deployments from the `dev` branch only,
  and `sit` from `sit` only. A pull request, or a job on any other branch, can't get those
  secrets, whatever its workflow file says. This is required. Without it, any branch could deploy
  with the environment's secrets.
- **Each environment's deploys manage only its own namespace.** `scripts/make-deployer.sh` binds
  the GitHub identity `github:<repository>:<environment>` to a Role that covers what the chart
  creates inside one namespace: no cluster-wide rights, no other namespace, no nodes. dev's deploys
  can't touch sit.
- **That namespace can't reach the node.** It enforces the `baseline` Pod Security Standard, so a
  Deployment made by a deploy can't run privileged containers or mount host paths. The Role has
  no rights on namespaces, so it can't remove that.
- **Nobody pushes straight into an environment.** The `dev` and `sit` branches are protected:
  changes come through a pull request with `ci-ok` passing, and `sit` needs a review from
  **Release Approvers**. The `sit` Environment also lists Release Approvers as **required
  reviewers**, so a deploy to sit waits for their approval. Required.
- **The cluster pulls with each deploy job's own short-lived token.** Before Helm runs, the deploy
  job writes its `GITHUB_TOKEN` (`packages: read`) as the Secret `registry-pull`; it stops working
  when the job ends. The images stay on the server, so pods that restart don't need to pull. A pod
  that must pull later (the server rebuilt, its image cache cleared) shows `ImagePullBackOff`:
  re-run the last deploy.
- **No secret is stored in the cluster, on the server's disk or in GitHub** (the RITE application
  server standard). Each pod's start command (`sdk/vault-start`) reads the secrets it needs from
  OCI Vault, signed in as the server (instance principal), into its own memory: its environment,
  or files in an in-memory volume. A missing secret stops the pod (exit 78). Helm's release values
  hold only the Vault names. The registry login is the deploy job's own token, dead once the job
  ends; k3s encrypts Secrets at rest anyway (`--secrets-encryption`).
- **Inside the namespace, a pod answers only the pods that use it** (NetworkPolicies): Redis, OPA
  and Core only Aegis's own pods, Kafka those and itself, kb-api those and kb-worker, TEI and Qdrant
  only the knowledge base, Core's database only Core. The backend stays open to the host's nginx.
  No pod gets a Kubernetes service-account token, and every pod runs as a user that isn't root,
  with no added capabilities and the default seccomp profile.
- **A missing secret fails a deploy at once.** Before an upgrade, a short Job (`vault-check`)
  reads every secret the release needs from Vault; a missing one, or one the server may not read,
  stops the deploy with its name in that Job's log, before anything changes.
- **Only the pods that read Vault can reach the server's metadata service**, which is what signs
  them in as the server. A NetworkPolicy (`no-instance-metadata`) blocks it for every other pod in
  the namespace (Kafka, OPA, TEI, Qdrant), and an nftables rule on the server blocks it for the
  runner's user, so a pull request's job can't read Vault either.

**What remains:** a pull request's job runs on the Kubernetes server itself, so during that job it
can reach the cluster's Services over the network (Core and Kafka have no login). It can't keep
anything running past its job. Stronger: run the runner in its own VM, or inside the cluster with
Actions Runner Controller, instead of on the node.

## What runs in the cluster

| | Kind | Notes |
|---|---|---|
| backend | Deployment, 1 replica | waits for PostgreSQL, Redis, Core, OPA and Kafka; creates the detections topic; applies the migrations and adds the first Admin at start |
| worker, celery-worker, celery-beat | Deployments | wait for the backend |
| signals | Deployment + volume | keeps its Loki read positions |
| kb-api | Deployment | applies kb's migrations at start (init container); `/packs` comes from the backend image of the same commit |
| kb-worker | Deployment | waits for kb-api; shares the `kb-objects` volume with it |
| redis, kafka, tei | Deployments + volumes | `tei` downloads the embedding model (~2 GB) on its first start; Redis reads its password from Vault |
| core (Temporal), opa | Deployments | OPA loads `policies/aegis`; Core keeps its two databases on `core-db` |
| core-db | Deployment + volume | Core's own PostgreSQL; only `core` can reach it; its password is in Vault |
| qdrant | **off** | vectors are in PostgreSQL (`KB_VECTOR_BACKEND=pgvector`); turn on with `qdrant.enabled: true` |
| Aegis's PostgreSQL | **not in the cluster** | your server, at `POSTGRES_HOST`, one schema per environment (`POSTGRES_SCHEMA`, `KB_DB_SCHEMA`); it must accept connections from the cluster's pods |

**From outside:** the backend's Service is a NodePort on the server's `127.0.0.1` only (dev `30080`,
in `values-dev.yaml`; k3s runs with `--kube-proxy-arg=nodeport-addresses=127.0.0.1/32`). The host's
nginx sends the site to the console (aegisrite-web, NodePort `30090` in the same namespace), whose
own nginx forwards `/api` to the backend; TLS ends at the load balancer.

**Restarts:** each pod restarts only when a setting it uses changes. Aegis's own pods restart on any
setting, kb on its settings, Core on its database settings, Kafka on its cluster id, and TEI on its
model. A secret changed in Vault is read at the pod's next start: `kubectl -n aegisrite rollout
restart deployment`.

**Running a command in a pod** (`kubectl exec`) starts it without the secrets, which only the
pod's main process read from Vault. Give it that process's environment:
`kubectl -n aegisrite exec deploy/worker -- python /scripts/app_env.py python -m app.cli ...`.

**Volumes** are separate PersistentVolumeClaims, kept when the release is uninstalled. To make
one bigger, raise its size in the values file. This needs a StorageClass with
`allowVolumeExpansion: true`, and volumes can never be made smaller.

The Service names (`backend`, `redis`, `kafka`, `core`, `opa`, `tei`, `kb-api`) match the host
names in `.env.example`, so those settings stay the same as on Docker.

## One-time setup

The full checklist, with every variable and secret, is in [SETTINGS.md](SETTINGS.md).

### 1. and 2. The server: k3s, the runner, the namespaces (infra)

All of it, step by step, is in [SERVER-SETUP.md](SERVER-SETUP.md): k3s installed with GitHub's
sign-in trusted for this repository's deploys, the nftables rule, nginx, the runners,
the OCI policy for Vault, and `make-deployer.sh` for the two namespaces. Done once; nothing in it
expires. Where it departs from the RITE application server standard: [EXCEPTIONS.md](EXCEPTIONS.md).

### 3. GitHub Environments

In **Settings > Environments**, create `dev` and `sit`. In each, under **Deployment branches and
tags**, choose **Selected branches** and add only the environment's own branch (`dev`, or `sit`).
In `sit`, also tick **Required reviewers** and add the **Release Approvers** team. Then add the
variables and secrets from [SETTINGS.md](SETTINGS.md).

Protect both branches too (**Settings > Rules > Rulesets**): require a pull request and the status
check `ci-ok`; for `sit`, also a review from Release Approvers (the existing "Require Ramesh
approval" ruleset already covers `sit`). On `main`, make `ci-ok` the required status check: the
old check names from `CI-CD.yml` no longer run on pull requests.

### 4. The registry

Nothing to set up: the images go to GitHub's container registry as the private package
`aegisrite-service` of this repository, created by the first `publish`. It counts against the
organisation's GitHub Packages storage; the pipeline keeps the newest 200 versions.

### 5. The database and the secrets (once per environment)

Aegis's and kb's schemas and logins (and the `vector` extension, in `public`, for pgvector) must
exist on the PostgreSQL server: the DBA makes them ([docs/external-database.md](../../docs/external-database.md)).
Core needs nothing there: its databases are on its own PostgreSQL in the cluster. The server's
firewall and `pg_hba.conf` must accept connections from the cluster's pods (on k3s, the node's
address). If they don't, the backend's `wait-for-dependencies` log says `waiting for <host>:5432`.

Put the environment's secrets in OCI Vault and let the server read them ([SETTINGS.md](SETTINGS.md),
section 2). The server must reach OCI's auth and secrets endpoints (`auth.<region>.oraclecloud.com`,
`secrets.vaults.<region>.oci.oraclecloud.com`), through a NAT or service gateway.

### 6. First deploy

Push to `dev` (or **Run workflow** on `dev`). The first deploy takes longer, because `tei`
downloads the embedding model. Watch it with `kubectl -n aegisrite get pods -w`.

## Working on the chart locally

Helm reads files only from inside the chart, and the chart needs settings, so make both first.
The copies are git-ignored; delete `settings.json` afterwards.

```bash
bash .github/deploy/scripts/sync-chart-files.sh
python3 .github/deploy/scripts/aegis_env.py check --sample settings.json     # .env.example's values
helm template aegis .github/deploy/helm/aegisrite -f .github/deploy/helm/aegisrite/values-dev.yaml \
  -f settings.json --set image.repository=x/aegisrite-service --set image.tag=x
```

A setting you add to `.env.example` reaches the cluster with no other change. If it has a value
in `.env.example`, deploys fail until it is set in GitHub. If Kubernetes doesn't need it, add it
to `IGNORED` in `scripts/aegis_env.py`. If it's a password or token, add it to `SECRET_KEYS` and
put it in each environment's Vault (it reaches Aegis's own pods; kb's and Core's are listed apart in
`aegis_env.py`). Never pass one in the deploy job: `deploy-check` fails if it does.
