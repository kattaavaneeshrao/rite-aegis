# Deploying to the server by hand, to the RITE application server standard

For the server admins (`opc`), the OCI admin and the deployers (`applmgr`). This runs aegisrite-service and its
console on a RITE application server (aegdevapp for dev) the way the standard says every app runs:
- as `applmgr`, a systemd user service, containers on rootless Podman, no root;
- everything in `/u01`;
- secrets read from OCI Vault with `rite-secret` into memory at every start, none on disk;
- only `127.0.0.1`, on a port from the server's register;
- every release a known commit, with a way back.

It runs the images CI publishes and builds nothing.

| What | Where it comes from |
|---|---|
| Images | GitHub's registry, published by CI on every push to `dev`: `ghcr.io/<owner>/aegisrite-service:backend-<commit>` and `:kb-<commit>`, and the console `ghcr.io/<owner>/aegisrite-web:dev` (or one commit) |
| The commit's files (compose files, OPA policies, Core's and Kafka's config, the packs) | a git bundle copied to `/u01/stage`: no GitHub login on the server |
| Settings | the plain settings file `/u01/apps/aegis/config/dev.env`, its `[aegisrite-service]` section. It holds no secret |
| How the service runs (images, port, which secrets) | `/u01/apps/aegis/config/aegis.env`: names only |
| Passwords and keys | OCI Vault, read by `rite-secret` at every start (the table below) |
| Aegis's database | the environment's PostgreSQL (`POSTGRES_HOST`), external |
| Core's (Temporal's) data | a PostgreSQL container of its own, `aegis-core-db` (volume `aegis_core_db_data`) |

Files: [server/](server/) ([aegis-deploy.sh](server/aegis-deploy.sh), [aegis-start.sh](server/aegis-start.sh),
[aegis.service](server/aegis.service), [aegis.env.example](server/aegis.env.example)),
[docker-compose.server.yml](docker-compose.server.yml) on top of [docker-compose.yml](docker-compose.yml), and the
`docker-env` command of [aegis_env.py](../.github/deploy/scripts/aegis_env.py).

**Manual or automatic, one at a time.** The automatic deploy (CI to k3s, switched on per environment by the
repository variable `K8S_DEPLOY_ENABLED`) is unchanged: it reads the **encrypted** `/etc/aegis/dev.env` with the
age key `SETTINGS-AGE-KEY` ([SETTINGS-FILE-GUIDE.md](../.github/deploy/SETTINGS-FILE-GUIDE.md)). Deploying by
hand, leave `K8S_DEPLOY_ENABLED` unset (or without `dev`): both would serve the same console and use the same database.

## How it runs

```
/u01/stage/aegisrite-service.bundle      the commits' files, copied from a laptop
/u01/apps/aegis/releases/<commit>/       one release per commit deployed
/u01/apps/aegis/current -> releases/<commit>
/u01/apps/aegis/config/aegis.env         how the service runs (no secret)
/u01/apps/aegis/config/dev.env           the settings (no secret)
/u01/apps/aegis/bin/aegis-deploy.sh      deploys a commit
/u01/apps/aegis/bin/aegis-start.sh       the service's start script
/u01/logs/aegis/aegis.stdout.log         every container's log
/u01/logs/aegis/deploys.log              who deployed what, from which commit
~applmgr/.config/systemd/user/aegis.service
```

At every start, `aegis.service` runs `aegis-start.sh`. It:
1. reads each secret named in `aegis.env` with `rite-secret`;
2. writes Compose's settings and the two key files into the service's runtime folder `/run/user/<uid>/aegis`
   (memory only, `applmgr` only, gone when the service stops);
3. runs the stack with Docker Compose (the client only) on `applmgr`'s rootless Podman, in the foreground.

A missing secret or a wrong setting stops it with exit 78, which systemd doesn't retry.

Only the console is published, on `127.0.0.1:FRONTEND_PORT`. The console passes `/api` to the backend inside the
stack, and every other service is reached only inside the stack. As with the standard's `docker-vault-run.sh`, Podman
keeps a running container's settings, its passwords included, in `applmgr`'s container storage. When the service
stops, it removes the containers.

## The secrets in OCI Vault

Each is stored as `<CDB>-<PDB>-<NAME>` (dev: `AEGNP-AEGDEV-<NAME>`) and must be on the server's allow-list,
`APP_SECRETS` in `/etc/rite-secret.conf`. Make them in OCI Cloud Shell and pipe each value straight into Vault, so no
copy stays on a laptop. Give `dev` and `sit` different values for every one.

| NAME | What it is | How to make it |
|---|---|---|
| `POSTGRES-PASSWORD` | password of Aegis's database login (`POSTGRES_USER`; dev: `aegis_dev`) | from the DBA |
| `KB-DB-PASSWORD` | password of the knowledge base's login (`KB_DB_USER`; dev: `aegis_dev_kb`). It also runs kb's migrations when `KB_MIGRATION_DB_USER` is the same login | from the DBA |
| `CORE-DB-PASSWORD` | password of Core's own PostgreSQL, `aegis-core-db`. It is set on the first start; **don't change it afterwards** (the container keeps the first one) | `openssl rand -base64 32` |
| `REDIS-PASSWORD` | password of the stack's Redis (sign-in sessions, Celery) | `openssl rand -base64 32` |
| `SESSION-SECRET` | signs the console's sign-in cookies | `openssl rand -base64 48` |
| `KB-JWT-SECRET` | signs the backend's calls to the knowledge base | `openssl rand -base64 48` |
| `ADMIN-INITIAL-PASSWORD` | the first Admin's password (`ADMIN_EMAIL`). It works once; the Admin then chooses their own | any strong password |
| `INTEGRATIONS-KEY` | encrypts the saved secrets of System Maps, AI models, action endpoints and email settings, and seals approvals. **Never change it** once the environment is in use | `python3 -c "import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"` |
| `ACTION-SIGNING-KEY` | the Ed25519 key that signs action tokens (the whole PEM file; `rite-secret` returns it on one line and the start script puts the line breaks back) | `openssl genpkey -algorithm ed25519` |
| `ENTRA-CLIENT-SECRET` | Microsoft sign-in (dev: yes). Leave it out of `VAULT_SECRETS` when `SIGN_IN_METHODS` has no `microsoft` | from the Entra app registration |
| `GHCR-PULL-TOKEN` | lets the deploy pull the images: a GitHub token that can only read packages (classic, `read:packages`, authorized for the organization's SSO) | GitHub, by the account named in `REGISTRY_USER` |

Optional, only if used: `SMTP-PASSWORD` (an SMTP login for email), `KB-MIGRATION-DB-PASSWORD` (a separate login runs
kb's migrations). Name each in `VAULT_SECRETS` in `aegis.env`, as `SMTP_PASSWORD=SMTP-PASSWORD`.

**Database passwords by schema.** The standard names a schema's password after the schema (`need DB_PASSWORD
<SCHEMA>`). If the DBA stored them that way (e.g. `AEGNP-AEGDEV-AEGIS_DEV`), put those names in `VAULT_SECRETS`
instead: `POSTGRES_PASSWORD=AEGIS_DEV KB_DB_PASSWORD=AEGIS_DEV_KB`, and list the schemas in `SCHEMAS`.

Check as `applmgr` that each one is readable, without showing it:

```bash
for n in POSTGRES-PASSWORD KB-DB-PASSWORD CORE-DB-PASSWORD REDIS-PASSWORD SESSION-SECRET KB-JWT-SECRET \
         ADMIN-INITIAL-PASSWORD INTEGRATIONS-KEY ACTION-SIGNING-KEY ENTRA-CLIENT-SECRET GHCR-PULL-TOKEN; do
  printf '%-24s %s\n' "$n" "$(rite-secret "$n" 2>/dev/null | wc -c) bytes"
done
```

`0 bytes` means the name is not on the allow-list or not in Vault (`journalctl -t rite-secret`, as `opc`).

## Once, on the server (`opc`)

The server base of the standard comes first: `/u01`, `applmgr` with lingering on, nginx, `rite-secret`.

1. **Podman, Docker Compose, SELinux and resource limits for `applmgr`.**
   ```bash
   sudo dnf install -y podman
   grep applmgr /etc/subuid /etc/subgid     # both must list a range; if not: sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 applmgr

   # Docker Compose, the client only (2.24.4 or later), in /u01/software. VER: the latest release on
   # https://github.com/docker/compose/releases. On an Arm (Ampere) VM, take docker-compose-linux-aarch64.
   VER=v2.<x>.<y>
   cd /tmp
   curl -fLO https://github.com/docker/compose/releases/download/$VER/docker-compose-linux-x86_64
   curl -fLO https://github.com/docker/compose/releases/download/$VER/docker-compose-linux-x86_64.sha256
   sha256sum -c docker-compose-linux-x86_64.sha256
   sudo install -d /u01/software/docker-compose-$VER
   sudo install -m 755 docker-compose-linux-x86_64 /u01/software/docker-compose-$VER/docker-compose

   # Containers may read the releases' files under SELinux.
   sudo install -d -o applmgr -g applmgr /u01/apps/aegis /u01/apps/aegis/releases /u01/logs/aegis
   sudo semanage fcontext -a -t container_file_t '/u01/apps/aegis/releases(/.*)?'
   sudo restorecon -R /u01/apps/aegis/releases

   # The containers' memory and CPU limits (rootless Podman on cgroup v2, Oracle Linux 9).
   sudo mkdir -p /etc/systemd/system/user@.service.d
   printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/delegate.conf
   sudo systemctl daemon-reload && sudo systemctl restart user@$(id -u applmgr)
   ```
2. **The allow-list.** Add the names of the table above to `APP_SECRETS` in `/etc/rite-secret.conf`, and the schemas
   to `SCHEMAS` if the DBA named the passwords by schema. Check with `rite-secret --list`.
3. **The port.** Pick a free port from the server's register (17000–17999), record it there for `aegis console`, and
   put it in `aegis.env` (step 4) as `FRONTEND_PORT`.
4. **The public site**, `/etc/nginx/conf.d/aegis.conf` (dev: `ard.rite.digital`, the port from step 3):
   ```nginx
   server {
       listen 80;
       server_name ard.rite.digital;
       location / {
           proxy_pass http://127.0.0.1:17100;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto https;
           proxy_buffering off;   # the console's streamed answers
       }
   }
   ```
   Then `sudo nginx -t && sudo systemctl reload nginx`. If nginx answers 502 and its error log says
   `Permission denied`, SELinux keeps it from the port: `sudo setsebool -P httpd_can_network_connect 1`.
5. **Logs.** `/u01/logs/aegis/aegis.stdout.log` is rotated with the rest of `/u01/logs` (daily, 30 days). systemd
   keeps it open, so its rule needs `copytruncate`.

## Once, as `applmgr`

```bash
sudo -iu applmgr
systemctl --user enable --now podman.socket
install -d -m 700 /u01/apps/aegis/config /u01/apps/aegis/bin
```

1. **`/u01/apps/aegis/config/aegis.env`**: copy [server/aegis.env.example](server/aegis.env.example) and fill in the
   `<…>` values: the GitHub owner in the image names, `COMPOSE_BIN` (the version installed above), `FRONTEND_PORT`,
   `REGISTRY_USER`. Fix `VAULT_SECRETS` if the DBA named the passwords by schema. `chmod 600` it.
2. **`/u01/apps/aegis/config/dev.env`**: the plain settings file, `chmod 600`. Its `[aegisrite-service]` section
   holds every setting. The template, with an explanation of each, is
   [.github/deploy/settings-file.example.env](../.github/deploy/settings-file.example.env). The other sections
   (`[aegisrite-web]`, …) are ignored here. No password, token or key goes in it: the start script refuses one.

## Deploy

1. Find the commit: a push to `dev` whose CI run is green. That run published its images, and its summary lists them.
2. On a laptop, bundle the branch that holds it and copy the bundle to the server:
   ```bash
   git fetch origin
   git bundle create aegisrite-service.bundle origin/dev
   scp aegisrite-service.bundle <your login>@aegdevapp:/tmp/
   ```
3. On the server:
   ```bash
   sudo -iu applmgr
   install -m 644 /tmp/aegisrite-service.bundle /u01/stage/aegisrite-service.bundle
   /u01/apps/aegis/bin/aegis-deploy.sh <commit sha>
   ```
   **The first time**, `bin/` is still empty: run the script out of the bundle instead.
   ```bash
   git init -q /tmp/aegis-src
   git -C /tmp/aegis-src fetch -q /u01/stage/aegisrite-service.bundle '+refs/*:refs/bundle/*'
   git -C /tmp/aegis-src checkout -q --detach <commit sha>
   bash /tmp/aegis-src/docker/server/aegis-deploy.sh <commit sha> && rm -rf /tmp/aegis-src
   ```
   The script:
   1. makes `releases/<commit>/` from the bundle;
   2. pulls the commit's images and the console's. It signs in to GitHub's registry with `GHCR-PULL-TOKEN`, held in
      memory, and signs out. Nothing has stopped yet;
   3. installs the release's `aegis-start.sh`, `aegis-deploy.sh` and `aegis.service`;
   4. points `current` at the release, notes it in `deploys.log` and restarts the service. The backend applies its
      migrations as it starts, and `kb-migrate` applies the knowledge base's;
   5. waits until every container is healthy, then runs the same smoke test as the automatic deploy. With
      `AEGIS_PUBLIC_HOST` set, it also checks the console through host nginx.

   The first start downloads the other images (PostgreSQL, Redis, Kafka, Temporal, OPA, TEI) and TEI's embedding
   model (about 2 GB), so it takes a while.
4. Once https://ard.rite.digital answers from here, the console deployed in k3s (NodePort 30090) is no longer used
   and can be removed.

To deploy another console version, change `AEGIS_SERVER_WEB_TAG` in `aegis.env` and deploy the same commit again.
Old releases stay in `releases/`. Delete one only if it is neither `current` nor the one to go back to.

## Day to day (as `applmgr`)

| Task | Command |
|---|---|
| Status / restart / stop | `systemctl --user status aegis` (or `restart`, `stop`) |
| Follow the log | `tail -f /u01/logs/aegis/aegis.stdout.log` |
| Containers and their health | `podman ps -a --filter label=com.docker.compose.project=aegis` |
| One container's log | `podman logs --tail 100 aegis-backend` |
| What is deployed | `readlink /u01/apps/aegis/current`; history in `/u01/logs/aegis/deploys.log` |
| Go back | `/u01/apps/aegis/bin/aegis-deploy.sh <previous commit>` (a migration that already ran isn't undone) |
| Change a setting | edit `config/dev.env`, then `systemctl --user restart aegis` |
| Rotate a secret | change it in Vault, then `systemctl --user restart aegis` |
| Check through nginx | `curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: ard.rite.digital' http://127.0.0.1/` |

## If it fails

The deploy names the problem, never a value. If the stack doesn't become healthy, it prints the containers' state and
the end of the log, and the command that goes back to the previous release.

| Message | Fix |
|---|---|
| `aegis-start: cannot read <NAME> from Vault` (exit 3 / 4) | 3: add `<NAME>` to `APP_SECRETS`; 4: the secret isn't in Vault as `<CDB>-<PDB>-<NAME>`, or the VM may not read it |
| `<KEY> was not read from OCI Vault: name it in VAULT_SECRETS` | add `<KEY>=<NAME>` to `VAULT_SECRETS` in `aegis.env` |
| `<KEY> is a password or token …` | remove it from `dev.env`; it belongs in Vault |
| `missing variable <KEY>` / `<KEY> is not a setting …` / `<KEY> is not read from the settings file …` | fix `[aegisrite-service]` in `dev.env` |
| `set FRONTEND_PORT in config/aegis.env …` | a port from the register, 17000–17999 |
| `the settings file is encrypted …` | `config/dev.env` must be the plain file |
| `can't pull …backend-<commit>` | CI didn't publish that commit (only pushes to `dev` publish) |
| `can't sign in to ghcr.io …` | `GHCR-PULL-TOKEN` is missing, expired, or lacks `read:packages`/SSO; or `REGISTRY_USER` is wrong |
| `the bundle doesn't hold <commit>` | bundle a branch that has the commit |
| `Podman's socket is off` / `lingering is off` | `systemctl --user enable --now podman.socket` / `sudo loginctl enable-linger applmgr` (as `opc`) |
| `the requested cgroup controller … is not available` (in the log) | step 1's `Delegate=` drop-in is missing |
| a container can't read `/policies`, `/run/secrets/…` (`Permission denied`) | SELinux labels: step 1's `semanage fcontext` and `restorecon`, then deploy again |

## Not yet tried on a server

This stack (17 containers, with Kafka, Temporal and TEI) has not yet run on rootless Podman. The compose files are
checked (`docker compose config`), not run. On the first deploy, watch for:
- the cgroup limits (step 1);
- SELinux labels on the mounted files;
- `podman ps` health states;
- host names: the backend no longer gets `host.docker.internal:host-gateway`; Podman adds `host.docker.internal`
  itself.
