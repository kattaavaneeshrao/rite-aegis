# Exceptions to the RITE application server standard: Aegis on k3s

**For:** the owners of the RITE application server standard, and the infra team that approves the
server.
**Server:** the Aegis OCI server for the `dev` environment (one VM, k3s, namespaces `aegisrite` and `sdlc`).
**Asked by:** the Aegis team.

Aegis runs on a single-node Kubernetes (k3s), deployed by a GitHub Actions runner on the same
server. That meets the standard nearly everywhere: no secrets on disk (every pod reads its secrets
from OCI Vault at start, signed in as the server, into memory only; exit code 78 when one is
missing), everything under `/u01`, applications on `127.0.0.1` only, Vault names
`<CDB>-<PDB>-<NAME>`, and no stored GitHub or cluster credential for deploying (the pipeline signs
in with GitHub's short-lived OIDC token). Some points can't meet it as written. Each is below with
why, what limits the risk, and what would remove it.

## 1. k3s runs as root

**Rule:** nothing runs as root.

**Why it must:** k3s is the Kubernetes node itself. It sets up the pods' network (iptables or
nftables, network namespaces), cgroups and mounts, which only root can do. Rootless k3s exists but
is experimental, and it lacks what Aegis relies on: NetworkPolicy enforcement and NodePorts bound
to `127.0.0.1`.

**What limits it:**
- No Aegis process runs as root. Every pod runs as an unprivileged user (10001 for Aegis, each
  third-party image's own user otherwise), with no added capabilities, no privilege escalation and
  the default seccomp profile, and without a Kubernetes API token.
- The namespaces enforce the `baseline` Pod Security Standard: no privileged containers, host
  paths, host network or host PIDs.
- The pipeline's sign-in can manage only its own namespace, nothing cluster-wide.
- NetworkPolicies: each internal service answers only the pods that use it; only the pods that
  read Vault can reach the metadata service.

**What would remove it:** a managed Kubernetes cluster (OKE) instead of k3s on the VM.

## 2. GitHub runners on the server

**Rule:** no GitHub credentials on servers.

**Why it can't be met:** a deploy has to run where it can reach the cluster, which is only on this
server (the API server isn't exposed). So each repository that deploys here (aegisrite-service,
aegisrite-web, aegis-sdlc-publicapi, aegis-sdlc-service) has a self-hosted GitHub runner here,
registered once by infra. A registered runner keeps its own
credentials, which let it take jobs for that one repository.

**What limits it:**
- No GitHub token is stored: registration used GitHub's one-hour token. The runner's credentials can
  only take that repository's jobs; they can't read or change code, secrets or settings.
- Jobs run as `github-runner`: no sudo, not in the docker group, no kubeconfig.
- Only a job in the `dev` or `sit` GitHub environment, which only those branches may use, can sign in
  to the cluster; a pull request's job can't, and an nftables rule blocks the runner's user from the
  metadata service, so it can't read Vault either.
- The runners stay registered between jobs, so a job could leave something behind for the next one;
  only people with write access to the repositories can run a job on them.

**What would remove it:** the runners on a VM of their own; or, for the leftover-job risk,
`scripts/single-use-runner.sh` (a fresh runner per job), which needs a registration token kept on
the server.

## 3. Kubernetes' own ports on the server's address

**Rule:** applications listen on `127.0.0.1` only (ports 17000–17999).

**Why it must:** the API server (6443) and the kubelet (10250) listen on the server's own address,
because the pods reach them through it; bound to `127.0.0.1`, CoreDNS and the volume provisioner
couldn't. The NodePorts are in Kubernetes' range (30090 the console, 30080 the backend), as infra agreed.

**What limits it:**
- The NodePorts answer on `127.0.0.1` only (`nodeport-addresses=127.0.0.1/32`); nginx reaches them
  there.
- The OCI security list opens only nginx's port to the load balancer. 6443 and 10250 are reachable
  from the server itself and its pods, nothing else.
- Both require authentication: 6443 accepts only k3s's own certificates and service accounts and
  GitHub tokens for this repository's `dev` and `sit` deploys; 10250 only the API server.

## 4. Secrets that Kubernetes keeps itself

**Rule:** no secrets on disk.

**What is on disk:** the cluster's own certificates and keys (the API server's, the service
accounts' signing key, the key that encrypts Secrets). No Aegis password, token or key is ever in the
cluster. The registry login is each deploy job's own GitHub token, written for that deploy and dead
when the job ends.

**What limits it:** all under `/u01/k3s`, root only; Secrets encrypted at rest
(`--secrets-encryption`).

**What would remove it:** a managed Kubernetes cluster (OKE), whose control plane keeps them.

## 5. The backend and the console share one namespace

**What:** on this server, `dev`'s backend (aegisrite-service) and console (aegisrite-web) are both in
the namespace `aegisrite`, as infra set it up. Each repository's deploys have their own RoleBinding,
but to the same Role, so the console's deploys could also change the backend's objects there.

**What limits it:** only jobs of those two repositories, in their `dev` GitHub environment (the `dev`
branch only), are bound to the namespace (the SDLC repositories' are bound to `sdlc` only); the namespace's network rules let the console's pod reach none of the
internal services (Redis, Kafka, OPA, Core, the knowledge base) but the backend's API; no secret is in the namespace.

**What would remove it:** a namespace of its own for the console (`aegisrite-web`), which the charts
already allow (`K8S_NAMESPACE`).

## 6. Docker on the k3s server, for the SDLC sandbox

**Rule:** no container runtime socket that is root on the server is given to an application; nothing an
application deploys runs as root.

**What:** the SDLC service's sandbox (`sandboxd`, in aegis-sdlc-service) starts a container per work item
through the Docker socket, and k3s has no Docker. By decision of the Aegis team (14 December 2026), Docker
runs on this server next to k3s, with `sandboxd` and its two egress proxies under Docker Compose. Whoever
controls `sandboxd`, or the socket, is root on the server. (The service's own sandbox test file says the
socket is for development and CI only; this is the exception to that.)

**What limits it:**
- The runner's user `github-runner` is not in the `docker` group. The pipeline starts the sandbox only
  through `/usr/local/sbin/sdlc-sandbox-deploy` (root-owned), the one command its sudoers rule allows,
  which accepts nothing but a 40-character commit SHA. The compose file, settings and image list it uses
  are root-owned files in `/u01/sdlc-sandbox`, installed by infra; the pipeline can only choose which
  published, scanned commit runs.
- The registry login is the deploy job's own short-lived token, given on stdin and kept in a temporary
  Docker config that the script removes; nothing stays on the server.
- `sandboxd` listens only on k3s's pod-network address (`10.42.0.1:17410`), so only the cluster's pods
  reach it, and it needs a token (from Vault) for every call. Its containers drop every capability and
  can't gain privileges.
- The work items' containers sit on internal Docker networks with no route out but the two allow-list
  egress proxies.

**What would remove it:** the sandbox on a VM of its own (no other workload beside the Docker socket), or
`sandboxd` starting Kubernetes pods instead of Docker containers.

## Smaller points

- **Files outside `/u01`:** the k3s binary (`/usr/local/bin`), its systemd unit, `/etc/rancher/k3s`,
  the runners in `/opt/actions-runner*` with their user services, the nftables rule in
  `/etc/nftables`, Docker (exception 6), `/usr/local/sbin/sdlc-sandbox-deploy` and its rule in
  `/etc/sudoers.d/sdlc-sandbox`. All configuration and data are under `/u01`.
- **No `rite-secret`:** each Aegis pod's start command (`aegis-vault-start`, in the image) does what
  `rite-secret`/`vault-start.sh` do: instance principal, `<CDB>-<PDB>-<NAME>`, exit 78 when a secret
  is missing, values never printed or written to disk.

## Asked

Approve points 1 to 6 for the Aegis `dev` server, to be reviewed if Aegis moves to OKE
or before production.
