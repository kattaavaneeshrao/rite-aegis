# Deploying the console to Kubernetes

`.github/workflows/ci-cd.yml` tests every change the same way aegisrite-service's pipeline does, and
on a push to `dev` (or `sit`) it publishes the console's image and deploys it next to the backend.
The server, the runners and the cluster are described in aegisrite-service:
`.github/deploy/SERVER-SETUP.md` (and its `README.md` for how the pipeline works).

| Branch | GitHub environment | Namespace | NodePort (on `127.0.0.1`) |
|---|---|---|---|
| `dev` | `dev` | `aegisrite`, shared with the backend | `30090` |
| `sit` | `sit` | to be decided (`K8S_NAMESPACE`) | `30091` |

## What it does

1. **Tests:** typecheck, unit tests, production build; the chart and the workflow are checked; the image
   is built and scanned (Trivy: a HIGH or CRITICAL finding with a fix available fails the run).
2. **Publish** (every push to `dev` or `sit`, once green): `ghcr.io/<owner>/aegisrite-web:<sha>` and
   `:<env>`, pushed with the job's own `GITHUB_TOKEN`. The package is private, linked to this
   repository; the newest 100 versions are kept.
3. **Deploy** (once the server is set up, `K8S_API_CA` set), on this repository's runner on the k3s
   server (label `aegis-dev`), in the GitHub environment `dev` or `sit`:
   - signs in to k3s with GitHub's OIDC token for the job (no stored login);
   - writes the job's `GITHUB_TOKEN` as the pull Secret `registry-pull-web` (dead when the job ends;
     the image stays on the server);
   - `helm upgrade --atomic` of the chart `helm/aegisrite-web`;
   - a smoke test from inside the pod: the page answers, and `/api` reaches the backend through the
     console. A failure rolls back to the previous release.

Until the server is set up, a push to `dev` tests, scans and publishes, and ends green with a notice.

## The console in the cluster

One Deployment and one Service (`aegis-web`). nginx, as user 101 (not root), serves the pages and
forwards `/api` to the backend (`http://backend.<namespace>.svc.cluster.local:8000`, the backend's Service in the same namespace, by its full name: nginx doesn't use the cluster's search domains).
It has no settings or secrets of its own and no Kubernetes API token. Nothing in the cluster may call
it (only the node: the host's nginx through the NodePort, and the kubelet's probes), and it can't
reach the server's metadata service. The host's nginx sends the site to it; TLS ends at the OCI load
balancer.

## Settings (GitHub, this repository)

| Name | Where | Value |
|---|---|---|
| `K8S_API_CA` | repository variable | the cluster's CA, printed by aegisrite-service's `make-deployer.sh` (the same value as there). Deploying starts once it is set |
| `K8S_API_SERVER` | repository variable, optional | default `https://127.0.0.1:6443` |
| `K8S_DEPLOY_ENABLED` | repository variable | `dev`, `sit` or `dev sit`: the environments to deploy. Not set: the image is published, nothing is deployed |
| `K8S_NAMESPACE` | environment variable, optional | default `aegisrite` for dev |
| `AEGIS_BACKEND` | environment variable, optional | only if the backend isn't the Service `backend` in the same namespace; then a full name, e.g. `http://backend.<namespace>.svc.cluster.local:8000` |
| `HELM_TIMEOUT` | environment variable, optional | default `10m` |

And the GitHub environments `dev` and `sit`, each limited to its own branch under **Deployment
branches and tags** (`sit` with Release Approvers as required reviewers), as in aegisrite-service.

**One-time, on the server** (aegisrite-service's `SERVER-SETUP.md`, steps 5 and 7): this repository's
own runner (`/opt/actions-runner-web`, user `github-runner`, label `aegis-dev`, registered once with a
GitHub registration token), and its permission on the namespace:
`REPO=RiteProductsPlatform/aegisrite-web bash .github/deploy/scripts/make-deployer.sh aegisrite dev`.

`release.yml` (pushes on `aegis-v2` to `ghcr.io/<owner>/aegisrite-web/aegis-web`, for the old server)
is unchanged.
