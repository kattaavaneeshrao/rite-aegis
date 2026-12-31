# Setting up the OCI server for Aegis (dev)

For the infra team. This server runs the `dev` environment of four repositories, each deployed by
its own pipeline:

| Repository | What | Namespace |
|---|---|---|
| aegisrite-service | Aegis's backend | `aegisrite` |
| aegisrite-web | Aegis's console | `aegisrite` |
| aegis-sdlc-publicapi | the SDLC public API (gateway) | `sdlc` |
| aegis-sdlc-service | the SDLC service | `sdlc`; its sandbox under Docker on this server (step 8) |

Done once per server; nothing here needs repeating later: no login to renew, no token to rotate. Aegis's own settings and secrets are in [SETTINGS.md](SETTINGS.md); how the
pipeline works is in [README.md](README.md). Where this differs from the RITE application server
standard, [EXCEPTIONS.md](EXCEPTIONS.md) says why.

Everything kept on the server is under `/u01`. Nothing listens beyond `127.0.0.1` except what
Kubernetes itself needs (step 2) and the SDLC sandbox on k3s's pod-network address (step 8), and the
OCI security list keeps those closed from outside.

| Step | Who | What |
|---|---|---|
| 1 | Infra | Packages, users, folders, outbound access |
| 2 | Infra | k3s, with GitHub's sign-in trusted for the four repositories' deploys |
| 3 | Infra | Block the runner's user from the metadata service (nftables) |
| 4 | Infra | nginx: the load balancer's traffic to the console |
| 5 | Infra | The GitHub runners, one per repository |
| 6 | OCI admin | Dynamic group and policy: the server may read the vault's secrets |
| 7 | Cluster admin (infra) | The namespaces `aegisrite` and `sdlc`, and the deploy permissions |
| 8 | Infra | The SDLC sandbox: Docker, its files, one script the runner may run as root |
| 9 | Infra (+ OCI admin) | Optional: the encrypted settings file, instead of GitHub's variables |
| 10 | Infra | Checks |

## 1. Packages, users, folders, outbound access

Oracle Linux 8 or 9.

```bash
sudo dnf install -y bash curl tar python3 nftables nginx
sudo mkdir -p /u01/k3s/auth
sudo useradd -m github-runner   # runs every repository's jobs: no sudo, not in docker
```

The server needs outbound HTTPS (443), through a NAT or service gateway, to:

| Host | For |
|---|---|
| `github.com`, `api.github.com`, `*.actions.githubusercontent.com`, `codeload.github.com` | the runner, and the deploy job's checkout |
| `token.actions.githubusercontent.com` | k3s checks the deploy jobs' sign-in tokens against GitHub's keys |
| `ghcr.io`, `pkg-containers.githubusercontent.com` | Aegis's images (GitHub's registry) and the embeddings image (TEI) |
| `registry-1.docker.io`, `auth.docker.io`, `production.cloudflare.docker.com` | the public images (Kafka, Redis, Temporal, OPA, PostgreSQL) |
| `huggingface.co`, `cdn-lfs.huggingface.co`, `*.hf.co` | TEI downloads its model (about 2 GB) on its first start |
| `get.helm.sh`, `dl.k8s.io` | the deploy job downloads `helm` and `kubectl` (checksum-verified) |
| `auth.<region>.oraclecloud.com`, `secrets.vaults.<region>.oci.oraclecloud.com` | the pods read their secrets from OCI Vault, signed in as the server |
| `get.k3s.io`, `github.com/k3s-io` | installing k3s (step 2) |
| `download.docker.com`, and the package registries in aegis-sdlc-service's `images/egress/allow-*.txt` | Docker (step 8), and what the SDLC sandbox's builds fetch through its allow-list proxies |

And to the RITE PostgreSQL server on its port (usually 5432).

## 2. k3s

GitHub's sign-in is trusted first, then k3s is installed with it. The file is in this repository:
[k3s/authentication-config.yaml](k3s/authentication-config.yaml). It accepts a GitHub token only for
the jobs of aegisrite-service, aegisrite-web, aegis-sdlc-publicapi and aegis-sdlc-service in the `dev` and
`sit` GitHub environments, so the pipelines need no stored cluster login. A listed repository gets
no rights from that alone: step 7 binds each one to its namespace.

**k3s already installed with an earlier file** (which listed only aegisrite-service and
aegisrite-web, or the SDLC repositories under their old names SDLC---PublicAPI and SDLC-Service): copy the new file over `/u01/k3s/auth/authentication-config.yaml` with the same
`install` line below. kube-apiserver reloads it by itself within a minute; if a deploy still says
the token isn't accepted, `sudo systemctl restart k3s` (the pods keep running).

```bash
sudo install -m 600 -o root -g root authentication-config.yaml /u01/k3s/auth/authentication-config.yaml

curl -sfL https://get.k3s.io | sudo INSTALL_K3S_VERSION=<the current stable v1.3x.y+k3s1> sh -s - server \
  --data-dir /u01/k3s \
  --write-kubeconfig /u01/k3s/k3s.yaml --write-kubeconfig-mode 600 \
  --disable traefik --disable servicelb \
  --secrets-encryption \
  --kube-proxy-arg=nodeport-addresses=127.0.0.1/32 \
  --kube-apiserver-arg=authentication-config=/u01/k3s/auth/authentication-config.yaml
```

| Flag | Why |
|---|---|
| `--data-dir /u01/k3s` | the cluster's data, images and volumes (the local-path StorageClass) under `/u01` |
| `--write-kubeconfig /u01/k3s/k3s.yaml`, mode 600 | the admin login, root only. Never give it to the runner's user |
| `--disable traefik --disable servicelb` | no ingress controller or load balancer in the cluster: the host's nginx (step 4) is the way in |
| `--secrets-encryption` | the cluster's Secrets encrypted at rest (Aegis keeps none there for long: its registry login is each deploy job's own short-lived token) |
| `nodeport-addresses=127.0.0.1/32` | NodePorts (30090 the console, 30080 the backend, 30100 the SDLC public API) answer on `127.0.0.1` only, for nginx |
| `authentication-config=…` | trust GitHub's OIDC tokens as described in the file. Kubernetes 1.34 or newer; for older k3s, change `apiVersion` in the file to `apiserver.config.k8s.io/v1beta1` |

The API server (6443) and the kubelet (10250) listen on the server's own address, which the pods
need. **The OCI security list (or NSG) must not open them, or any port but nginx's, to anything
outside the server.** Use the admin login as root: `sudo k3s kubectl ...`, or
`sudo KUBECONFIG=/u01/k3s/k3s.yaml kubectl ...`.

Check that the cluster's CoreDNS and local-path provisioner are running:
`sudo k3s kubectl get pods -n kube-system`.

## 3. The runner's user can't reach the metadata service

Any job on a runner, including a pull request's, runs as `github-runner`. The metadata service
(`169.254.169.254`) signs callers in as the server, which may read the vault's secrets, so that user
must not reach it. The pods that need it reach it through the cluster, not as this user.

```bash
sudo tee /etc/nftables/aegis-runner.nft > /dev/null <<'NFT'
table inet aegis_runner {
  chain output {
    type filter hook output priority 0; policy accept;
    meta skuid "github-runner" ip daddr 169.254.169.254 counter reject
  }
}
NFT
echo 'include "/etc/nftables/aegis-runner.nft"' | sudo tee -a /etc/sysconfig/nftables.conf
sudo systemctl enable --now nftables && sudo nft -f /etc/nftables/aegis-runner.nft
```

Check: `sudo -u github-runner curl -m 5 http://169.254.169.254/opc/v2/instance/` must fail, and the
same command as another user must answer.

## 4. nginx

TLS ends at the OCI load balancer, which sends plain HTTP to nginx on this server. nginx passes the
dev site to the console's NodePort on `127.0.0.1` (30090); the console's own nginx serves the pages
and forwards `/api` to the backend inside the cluster, so the browser talks to one address:

```nginx
# /etc/nginx/conf.d/aegis.conf
server {
    listen 80;
    server_name aegis-dev.<domain>;
    client_max_body_size 30m;
    location / {
        proxy_pass http://127.0.0.1:30090;   # the console; the backend's own NodePort is 30080
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
        proxy_read_timeout 300s;             # streamed answers (Ask Aegis)
        proxy_buffering off;
    }
}
```

`sudo nginx -t && sudo systemctl enable --now nginx`. On Oracle Linux with SELinux enforcing,
nginx needs `sudo setsebool -P httpd_can_network_connect 1` to reach the NodePorts.

In Aegis's settings, `TRUSTED_PROXY_HOPS` counts the proxies that add to `X-Forwarded-For` in front
of the backend: this nginx and the console's make `2`, plus `1` when the load balancer is an HTTP
listener (`3`). The backend's NodePort (30080) answers too, on `127.0.0.1`, for checks from the server.

## 5. The GitHub runners, one per repository

A runner belongs to one repository, so each repository that deploys here gets its own, all as the
user `github-runner`, all labelled `aegis-dev` (the workflows ask for
`runs-on: [self-hosted, aegis-dev]`). Each is registered once, with GitHub's registration token,
which expires after an hour; no GitHub token stays on the server.

| Repository | Runner folder |
|---|---|
| aegisrite-service | `/opt/actions-runner` |
| aegisrite-web | `/opt/actions-runner-web` |
| aegis-sdlc-publicapi | `/opt/actions-runner-public-api` |
| aegis-sdlc-service | `/opt/actions-runner-sdlc` |

1. A GitHub repository admin opens the repository's **Settings > Actions > Runners > New self-hosted
   runner** (Linux, x64) and passes the token from its `./config.sh` line to infra, privately, just
   before step 2.
2. Infra, with the runner package unpacked once per repository, in the folders above:

   ```bash
   sudo -iu github-runner
   cd /opt/actions-runner
   ./config.sh --url https://github.com/RiteProductsPlatform/aegisrite-service --token <token> --labels aegis-dev --unattended
   cd /opt/actions-runner-web
   ./config.sh --url https://github.com/RiteProductsPlatform/aegisrite-web --token <token> --labels aegis-dev --unattended
   cd /opt/actions-runner-public-api
   ./config.sh --url https://github.com/RiteProductsPlatform/aegis-sdlc-publicapi --token <token> --labels aegis-dev --unattended
   cd /opt/actions-runner-sdlc
   ./config.sh --url https://github.com/RiteProductsPlatform/aegis-sdlc-service --token <token> --labels aegis-dev --unattended
   ```

   Then a `systemctl --user` service for each folder, and once, as root,
   `loginctl enable-linger github-runner`, so they come back after a reboot.

Each shows as **Idle** under its repository's **Settings > Actions > Runners**, labelled
`self-hosted`, `Linux`, `X64`, `aegis-dev`. Don't give `github-runner` a kubeconfig, sudo, or the
`docker` group: the deploy signs in with GitHub's token (step 2).

These runners stay registered between jobs. `scripts/single-use-runner.sh` is a stricter option:
a fresh runner for every job, with everything the last job left removed; it needs a token that can
register runners kept on the server ([README.md](README.md), security model).

## 6. OCI: the server may read the vault's secrets

An OCI admin, once:

1. A **dynamic group** matching this server:
   `ANY {instance.id = '<the server's instance OCID>'}`.
2. A **policy** in the vault's compartment:
   ```
   allow dynamic-group <group> to read secret-bundles in compartment <compartment> where target.vault.id = '<vault OCID>'
   ```
3. The secrets themselves: [SETTINGS.md](SETTINGS.md), section 2 (nine per environment, named
   `<CDB>-<PDB>-<NAME>`; `aegis_env.py vault-names` lists them), plus the SDLC public API's two and the SDLC
   service's four to six (each repository's `.github/deploy/README.md`). Make them in OCI Cloud Shell and pipe each value
   straight into Vault, so no copy is left on a laptop.

## 7. The namespaces

As root on the server, with the admin login, once for each repository and its namespace:

```bash
export KUBECONFIG=/u01/k3s/k3s.yaml
bash .github/deploy/scripts/make-deployer.sh aegisrite dev                                                # Aegis's backend
REPO=RiteProductsPlatform/aegisrite-web bash .github/deploy/scripts/make-deployer.sh aegisrite dev        # Aegis's console
REPO=RiteProductsPlatform/aegis-sdlc-publicapi bash .github/deploy/scripts/make-deployer.sh sdlc dev      # the SDLC public API
REPO=RiteProductsPlatform/aegis-sdlc-service bash .github/deploy/scripts/make-deployer.sh sdlc dev        # the SDLC service
```

SDLC has a namespace of its own: Aegis's network rules in `aegisrite` would block calls into any
other pod there, and both would have a Redis named `redis`. Aegis's pods reach the gateway as
`public-api.sdlc.svc.cluster.local:8080`; the gateway reaches the SDLC service at
`sdlc-api.sdlc.svc.cluster.local:8000`.

The first run for a namespace creates it (with the `baseline` Pod Security label). Each run lets that
repository's `dev` deploy jobs, and only them, manage it, with a RoleBinding of its own. Each prints
the API server's address and CA: a GitHub admin sets them once as the repository variables
`K8S_API_SERVER` and `K8S_API_CA`, in **each** repository. They are public, not secrets.

## 8. The SDLC sandbox (Docker on this server)

The SDLC service (aegis-sdlc-service) runs most of itself in k3s, but its sandbox, `sandboxd`, starts a
container per work item through Docker, so it runs under Docker on this server, next to k3s. The Docker
socket is root on the server ([EXCEPTIONS.md](EXCEPTIONS.md), exception 6), so the runner never gets it:
the pipeline may run **one** root-owned script, which takes nothing from it but a commit SHA. The files
are in aegis-sdlc-service, `.github/deploy/sandbox/` (explained in its `.github/deploy/README.md`).

```bash
# Docker Engine and its compose plugin (Docker's own repository for Oracle Linux / RHEL), started at boot
sudo dnf install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
sudo systemctl enable --now docker

# the sandbox's files, root-owned; sandbox.env from sandbox.env.example with this environment's values
sudo install -d -o root -g root -m 0700 /u01/sdlc-sandbox
sudo install -o root -g root -m 0600 compose.yml run-images.json /u01/sdlc-sandbox/
sudo install -o root -g root -m 0600 sandbox.env /u01/sdlc-sandbox/sandbox.env

# the one script the runner's user may run as root
sudo install -o root -g root -m 0755 sdlc-sandbox-deploy /usr/local/sbin/sdlc-sandbox-deploy
echo 'github-runner ALL=(root) NOPASSWD: /usr/local/sbin/sdlc-sandbox-deploy' | sudo tee /etc/sudoers.d/sdlc-sandbox
sudo chmod 0440 /etc/sudoers.d/sdlc-sandbox && sudo visudo -c
```

- `github-runner` stays **out** of the `docker` group.
- In `sandbox.env`: `SDLC_IMAGE=ghcr.io/riteproductsplatform/aegis-sdlc-service`, the same vault OCID and
  prefix as the rest of dev, and `SANDBOX_BIND=<cni0's address>:17410` (`ip -4 addr show cni0`; usually
  `10.42.0.1`). The SDLC service's pods reach sandboxd there; nothing outside the server can.
- Docker on a k3s node: check after installing that pods still reach each other and the internet
  (`sudo k3s kubectl -n kube-system get pods`, then the first deploys). Docker sets the iptables FORWARD
  policy to DROP; k3s adds its own rules for the pod network, which normally keep it working.
- When a file in `.github/deploy/sandbox/` changes, install it again the same way.

The first SDLC deploy starts it: `sudo docker compose -p sdlc-sandbox ps` then shows `sandboxd` healthy
and the two egress proxies running.

## 9. Optional: the encrypted settings file

Only if this environment keeps its settings in a file on this server instead of GitHub's variables
([SETTINGS.md](SETTINGS.md), "The settings file"). Skip it otherwise; nothing else depends on it.
The full walk-through, with who does what, the settings to check and what each error means:
[SETTINGS-FILE-GUIDE.md](SETTINGS-FILE-GUIDE.md).
Everything below runs as root; the runner's user only ever reads the ciphertext.

1. **Tools:** `age` (with `age-keygen`) and the OCI CLI (`oci`), from Oracle Linux's repositories
   (EPEL for age) or their official release packages, checked against the published checksums.
2. **The key** (one per environment, never reused for sit), created in memory and kept only in Vault:
   ```bash
   sudo age-keygen -o /dev/shm/settings-age-key   # prints the public key: no need to note it
   ```
   An OCI admin creates the secret `<OCI_SECRET_PREFIX>SETTINGS-AGE-KEY` in this environment's vault
   with the file's whole content (OCI Console > Vault > Secrets > Create secret, plain text). Then
   `sudo shred -u /dev/shm/settings-age-key`. The policy of step 6 already lets the server read it.
3. **Folder, settings and the edit command:**
   ```bash
   sudo install -d -o root -g github-runner -m 0750 /etc/aegis
   sudo install -o root -g github-runner -m 0640 /dev/null /etc/aegis/settings.conf
   sudo tee /etc/aegis/settings.conf > /dev/null <<'CONF'
   OCI_VAULT_OCID=<the vault's OCID: ocid1.vault...>
   OCI_SECRET_PREFIX=<the prefix of the vault's secret names, e.g. AEGNP-AEGDEV->
   OCI_REGION=<the vault's region, e.g. us-ashburn-1>
   CONF
   sudo install -o root -g root -m 0700 .github/deploy/scripts/aegis-settings-edit.sh /usr/local/sbin/aegis-settings-edit
   ```
   `settings.conf` says where the vault is (not secret). The edit command reads it, and so does the
   deploy, through the runner's group: with the settings file, these three needn't be GitHub
   variables (a deploy refuses one set in both places). Don't add the edit command to sudoers for
   `github-runner`: only people with root edit settings. `sudo` doesn't search `/usr/local/sbin`
   on Oracle Linux: run it as `sudo /usr/local/sbin/aegis-settings-edit`.
4. **The first file**, from the current GitHub variables. A repository admin, with `gh` signed in:
   ```bash
   python3 .github/deploy/scripts/aegis_env.py to-file --github-env dev --out dev.env
   ```
   copies `dev.env` to the server (it holds no secret, but keep it private), and on the server:
   ```bash
   sudo aegis-settings-edit dev --import ~/dev.env && shred -u ~/dev.env
   ```
   This writes `/etc/aegis/dev.env`, encrypted though it keeps the plain file's name
   (root:github-runner, mode 640: the runner reads the ciphertext).
5. **The cluster side:** run step 7's script again: `make-deployer-all-dev.sh` (or
   `make-deployer.sh aegisrite dev` for aegisrite-service alone; both are safe to repeat).
   It adds the service account `aegis-settings`, a Role that may only update the Secrets
   `aegis-config`, `aegis-kb-env` and `aegis-core-env`, and those three Secrets, empty.
6. **GitHub**, environment `dev`: add the variable `SETTINGS_FILE` = `/etc/aegis/dev.env`, and
   delete the setting variables and `OCI_VAULT_OCID`, `OCI_SECRET_PREFIX`, `OCI_REGION` (now in
   `settings.conf`; the deploy names any that are left). Keep `VAULT_OPTIONAL_SECRETS`, the secret
   `POSTGRES_CA_PEM` and the deploy options.
7. **Deploy** (push to `dev`, or Run workflow). The `settings-apply` Job's log ends with
   `settings applied: N settings`.

Later changes: `sudo aegis-settings-edit dev`, then run the dev deploy. The decrypted text exists only
in RAM while the editor is open; the previous ciphertext stays beside the file as `dev.env.prev`.
For a history of every change, put `/etc/aegis` under etckeeper.

## 10. Checks

- [ ] `sudo k3s kubectl get nodes` shows the node Ready; `kube-system` pods are running.
- [ ] `ss -ltnp | grep -E ':(30080|30090|30100)'` shows them on `127.0.0.1` only, and `:17410` on cni0's address only (once deployed).
- [ ] From outside the server, only nginx's port answers (`6443`, `10250` and the NodePorts don't).
- [ ] As `github-runner`, `169.254.169.254` doesn't answer; as root, it does.
- [ ] Each repository's runner shows as idle under its **Settings > Actions > Runners**.
- [ ] The first deploys' "Cluster access" steps print `as github:RiteProductsPlatform/aegisrite-service:dev`,
      `as github:RiteProductsPlatform/aegisrite-web:dev`, `as github:RiteProductsPlatform/aegis-sdlc-publicapi:dev`
      and `as github:RiteProductsPlatform/aegis-sdlc-service:dev`.
- [ ] `sudo -u github-runner sudo -n -l` lists only `/usr/local/sbin/sdlc-sandbox-deploy`, and `id github-runner` shows no `docker` group.
- [ ] With the settings file (step 9): `sudo -u github-runner head -1 /etc/aegis/dev.env` shows
      `-----BEGIN AGE ENCRYPTED FILE-----`, `sudo -u github-runner cat /etc/aegis/settings.conf` shows only
      the three vault lines (it is readable: not secret),
      and `kubectl -n aegisrite auth can-i get secret/aegis-config --as=system:serviceaccount:aegisrite:aegis-settings` says `no`
      (it may update, never read).
