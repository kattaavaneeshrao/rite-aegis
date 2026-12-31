# Deploying the SDLC public API

The gateway is deployed the same way as Aegis's backend and console (aegisrite-service and aegisrite-web), on the
same k3s server, by this repository's own pipeline, [`.github/workflows/ci-cd.yml`](../workflows/ci-cd.yml).

| Branch | GitHub environment | Namespace | Values |
|---|---|---|---|
| `dev` | `dev` | `sdlc` (SDLC's own) | `helm/sdlc-public-api/values-dev.yaml` |
| `SIT` | `sit` | to be decided (`K8S_NAMESPACE`) | `helm/sdlc-public-api/values-sit.yaml` |

`sdlc`, not Aegis's `aegisrite`: Aegis's network rules there would block calls into the gateway, and both would have a
Redis named `redis`. Aegis's pods call the gateway at `http://public-api.sdlc.svc.cluster.local:8080`.

## What runs

| Object | What |
|---|---|
| Deployment and Service `public-api` | the gateway, port 8080; on `dev` also NodePort `30100` on the server's `127.0.0.1`, for nginx, if something outside the cluster must call it |
| Deployment, Service and volume `public-api-redis` | its Redis (replay store, counters, the run-time allow-list); the volume is kept if the release is removed |
| Job `public-api-vault-check` | before every install or upgrade: reads both secrets from Vault, so a missing one fails the deploy at once, named |
| ConfigMaps `public-api-config`, `public-api-repositories` | the settings below; no secret |
| NetworkPolicy `public-api-redis-ingress` | Redis answers the gateway only |

Pods run as non-root users with no service-account token, every capability dropped and the RuntimeDefault seccomp
profile.

## The pipeline

| Event | What happens |
|---|---|
| Pull request, nightly | the contract, the gateway's checks and tests, vault-start's tests, the chart and workflow checks, the image built, smoke-tested and scanned |
| Push to `dev` or `SIT` | the same, then the image goes to GitHub's registry (`ghcr.io/riteproductsplatform/aegis-sdlc-publicapi`, tags `<commit sha>` and `dev`/`sit`) with the job's own token, then the deploy |

The deploy runs only when:

1. the repository variable `K8S_DEPLOY_ENABLED` names the environment (e.g. `dev` or `dev sit`; not set, the images
   are published and nothing is deployed), and the repository variable `K8S_API_CA` is set (the server is ready);
   otherwise the run ends green with a notice;
2. the GitHub environment has the variables below; otherwise the deploy job ends green with a notice naming the missing
   ones.

The deploy job runs on this repository's runner on the server (label `aegis-dev`), signs in to k3s with GitHub's own
short-lived OIDC token (nothing stored), writes the registry login for this deploy, runs `helm upgrade --atomic`, then
checks `/readyz` and `/.well-known/jwks.json` from inside the pod and rolls back if they fail.

## Settings: the GitHub environment's variables

**Settings > Environments > `dev`**: Deployment branches: selected branches, `dev` only. Variables (none secret):

| Variable | Value on `dev` |
|---|---|
| `K8S_NAMESPACE` | `sdlc` |
| `OCI_VAULT_OCID`, `OCI_SECRET_PREFIX`, `OCI_REGION` | the same as Aegis's (one vault, one prefix, one policy) |
| `PUBLIC_API_AEGIS_BASE_URL` | `http://backend.aegisrite.svc.cluster.local:8000` |
| `PUBLIC_API_AEGIS_JWKS_URL` | `http://backend.aegisrite.svc.cluster.local:8000/.well-known/jwks.json` |
| `PUBLIC_API_AEGIS_EVENTS_URL` | `http://backend.aegisrite.svc.cluster.local:8000/api/v1/sdlc/events` |
| `PUBLIC_API_SDLC_BASE_URL`, `PUBLIC_API_SDLC_JWKS_URL` | SDLC-Service in the same namespace: `http://sdlc-api.sdlc.svc.cluster.local:8000` and `http://sdlc-api.sdlc.svc.cluster.local:8000/.well-known/jwks.json` |
| `PUBLIC_API_REPOSITORIES` | optional: the operator's allow-list as JSON, `{"aegis": ["github/<owner>/<name>", ...]}` |

Any other gateway setting from [`gateway/.env.example`](../../gateway/.env.example) may be added the same way
(`PUBLIC_API_RATE_LIMIT_PER_MINUTE`, `PUBLIC_API_WORKERS`, ...). The ones the chart sets itself, or that are secrets
(`PUBLIC_API_SIGNING_KEY_FILE`, `PUBLIC_API_REDIS_URL`, `PUBLIC_API_METRICS_TOKEN`, ...), are refused with a message.
[`scripts/gateway_settings.py`](scripts/gateway_settings.py) does this; the gateway job checks that its list matches the
gateway's settings.

**Repository variables** (Settings > Secrets and variables > Actions > Variables), the same values as in Aegis's
repositories, printed by aegisrite-service's `make-deployer.sh`:

| Variable | Value |
|---|---|
| `K8S_API_CA` | the CA line; setting it turns deploying on |
| `K8S_API_SERVER` | only if it isn't `https://127.0.0.1:6443` |

## Secrets: OCI Vault

In the same vault as Aegis, named `<OCI_SECRET_PREFIX><NAME>`, made in OCI Cloud Shell and piped straight into Vault:

| Name | How to make it |
|---|---|
| `PUBLIC-API-SIGNING-KEY` | `openssl genpkey -algorithm ed25519` (the whole PEM). The gateway signs with it; Aegis and SDLC-Service check its public half at `/.well-known/jwks.json` |
| `PUBLIC-API-REDIS-PASSWORD` | `openssl rand -hex 32` |

The pods read them when they start, signed in as the server (the same dynamic group and policy as Aegis). A secret
changed in Vault is read at the next restart: `kubectl -n sdlc rollout restart deployment`.

## On the server (infra)

In aegisrite-service's `.github/deploy/SERVER-SETUP.md`:

- the server's `authentication-config.yaml` lists this repository (step 2);
- this repository's runner, in `/opt/actions-runner-public-api`, label `aegis-dev` (step 5);
- `REPO=RiteProductsPlatform/aegis-sdlc-publicapi bash .github/deploy/scripts/make-deployer.sh sdlc dev` (step 7).

The first deploy's "Cluster access" step should print `as github:RiteProductsPlatform/aegis-sdlc-publicapi:dev`.

## The contract check's GitHub App

The CI job `contract-in-sync` compares this repository's `contracts/sdlc-service.v1.yaml` with aegis-sdlc-service's, so
the two never drift apart. aegis-sdlc-service is private, so the job needs read access to it. It gets it from a small
GitHub App, installed on that one repository, read-only: each run makes a token from it that is valid for one hour and
can only read that repository's files. The App is tied to no person and nothing expires. (Until it is set up, the secret
`SDLC_SERVICE_READ_TOKEN`, a fine-grained personal token with Contents: Read-only on aegis-sdlc-service, works too.)

A GitHub organisation owner, once:

1. **Create the App:** RiteProductsPlatform > Settings > Developer settings > GitHub Apps > **New GitHub App**.
   - Name: `aegis-sdlc contract check`; Homepage URL: `https://github.com/RiteProductsPlatform/aegis-sdlc-publicapi`.
   - Webhook: **untick Active** (it receives nothing).
   - Repository permissions: **Contents: Read-only** (Metadata: Read-only comes with it). Nothing else.
   - Where can it be installed: **Only on this account**. Then **Create GitHub App**.
2. **Note the App ID** shown at the top of the App's page (a number; public).
3. **Private keys > Generate a private key**: a `.pem` file downloads. It is the App's password: it goes only into the
   secret below, then delete the file.
4. **Install App** (left menu) > RiteProductsPlatform > **Only select repositories** > `aegis-sdlc-service` > Install.
5. In **aegis-sdlc-publicapi > Settings > Secrets and variables > Actions**:
   - Variables > New repository variable: `SDLC_CONTRACT_APP_ID` = the App ID.
   - Secrets > New repository secret: `SDLC_CONTRACT_APP_PRIVATE_KEY` = the whole `.pem` file's text.
6. Re-run the CI. `contract-in-sync` prints `reading aegis-sdlc-service with the GitHub App` and passes. The secret
   `SDLC_SERVICE_READ_TOKEN` can then be deleted, and that personal token revoked.

To stop it: uninstall the App, or delete the variable (the job then falls back to the personal token, or skips with a
warning).
