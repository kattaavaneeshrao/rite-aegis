# Moving an environment's settings into the encrypted settings file

A step-by-step guide for infra and the Aegis admins. It switches one environment (dev first, sit the
same way later) from keeping its settings as GitHub variables to keeping them in **one encrypted
file on that environment's own server**. Background and design: [SETTINGS.md](SETTINGS.md), "The
settings file". The same steps, shorter: [SERVER-SETUP.md](SERVER-SETUP.md), step 9.

**What changes:** only where the settings (not secret) are kept. Passwords, tokens and keys stay in
OCI Vault exactly as now. Until the last step, deploys keep using GitHub's variables, so nothing
breaks while you work through this; and the switch can be undone (step 9 of this guide).

**This is the automatic deploy's file** (CI to Kubernetes, switched on by `K8S_DEPLOY_ENABLED`). The manual
deploy to the RITE application server standard ([docker/SERVER-DEPLOY.md](../../docker/SERVER-DEPLOY.md)) reads
the same settings plain, from `/u01/apps/aegis/config/dev.env`, and needs no age key. Deploy by one of the two at a
time.

**What the file holds:** [settings-file.example.env](settings-file.example.env), generated from
`.env.example`: **170 required and 7 optional settings**, each with its explanation. Of them, the 17
marked `[server]` must have this environment's own values (the list is below); the rest can keep
`.env.example`'s values unless you changed them in GitHub. The 11 secrets are marked `[secret]` and
are never in the file.

---

## Who does what

| Step | Who | Where | Time |
|---|---|---|---|
| 1. Install two tools | Infra | dev server, root | 10 min |
| 2. Make the key and store it in OCI Vault | Infra + OCI admin | dev server, OCI Console | 10 min |
| 3. Folder, settings and the edit command | Infra | dev server, root | 5 min |
| 4. Write this environment's settings | Aegis admin | a laptop with `gh` | 15 min |
| 5. Encrypt it onto the server | Infra | dev server, root | 5 min |
| 6. Let the cluster write the settings | Infra (cluster admin) | dev server, root | 2 min |
| 7. Point GitHub at the file | GitHub repository admin | GitHub | 5 min |
| 8. Deploy and check | Aegis admin | GitHub Actions, dev server | 15 min |

Do them in this order. Steps 1 to 6 change nothing for the running app.

---

## Step 1. Install two tools (infra, on the dev server)

| Tool | For |
|---|---|
| `age` (with `age-keygen`) | encrypting and decrypting the settings file when someone edits it |
| OCI CLI (`oci`) | reading the key from OCI Vault, signed in as the server (no password) |

From Oracle Linux's repositories (EPEL for `age`) or the projects' official release packages,
checked against their published checksums. Check:

```bash
age --version && age-keygen --version && oci --version
```

Nothing else is installed: no service, no database, no open port.

## Step 2. Make the key and store it in OCI Vault (infra + OCI admin)

One key per environment; never reuse dev's for sit.

```bash
sudo age-keygen -o /dev/shm/settings-age-key      # /dev/shm is RAM: the key never touches the disk
sudo cat /dev/shm/settings-age-key                # three lines: two comments and AGE-SECRET-KEY-1...
```

The OCI admin creates a secret in **dev's** vault (the one `OCI_VAULT_OCID` names):

- **Name:** `<OCI_SECRET_PREFIX>SETTINGS-AGE-KEY`, with the same prefix as dev's other secrets
  (e.g. `CDB1-PDB1-SETTINGS-AGE-KEY`)
- **Content:** the whole content of `/dev/shm/settings-age-key`, as plain text

Then, on the server:

```bash
sudo shred -u /dev/shm/settings-age-key
```

The server may already read this vault's secrets (SERVER-SETUP.md, step 6), so no policy changes.
The key now exists only in OCI Vault.

## Step 3. Folder, settings and the edit command (infra, root)

From a checkout of aegisrite-service's `dev` branch on the server:

```bash
sudo install -d -o root -g github-runner -m 0750 /etc/aegis
sudo install -o root -g github-runner -m 0640 /dev/null /etc/aegis/settings.conf
sudo tee /etc/aegis/settings.conf > /dev/null <<'CONF'
OCI_VAULT_OCID=<dev's vault OCID: ocid1.vault..., not the compartment's>
OCI_SECRET_PREFIX=<dev's prefix of the vault's secret names, e.g. AEGNP-AEGDEV->
OCI_REGION=<the vault's region, e.g. us-ashburn-1>
CONF
sudo install -o root -g root -m 0700 .github/deploy/scripts/aegis-settings-edit.sh /usr/local/sbin/aegis-settings-edit
```

`settings.conf` says where the vault is; it holds nothing secret. The edit command and the deploy
both read it (the deploy through the `github-runner` group), so these three are not GitHub
variables. Don't add `aegis-settings-edit` to any sudoers rule: only people with root edit settings.
`sudo` doesn't search `/usr/local/sbin` on Oracle Linux: run it as
`sudo /usr/local/sbin/aegis-settings-edit dev`.

## Step 4. Write this environment's settings (Aegis admin)

On a laptop with this repository and the GitHub CLI (`gh auth login`, with admin rights on
aegisrite-service). This writes dev's **current** GitHub variables as a plain file, leaving out
the secrets and the settings Kubernetes doesn't use:

```bash
python3 .github/deploy/scripts/aegis_env.py to-file --github-env dev --out dev.env
```

Then open `dev.env` beside [settings-file.example.env](settings-file.example.env) and check:

- **Every `KEY=value` line of the template is in `dev.env`.** A setting dev never had in GitHub
  comes from `.env.example`: copy its line from the template, with dev's value.
- **The 17 `[server]` settings have dev's values**, not the laptop ones:

  | Setting | dev's value is |
  |---|---|
  | `APP_ENV` | `development` (or `production`, which refuses the example passwords) |
  | `ADMIN_EMAIL`, `ADMIN_NAME` | the first Admin, added when the environment starts with none |
  | `CORS_ALLOWED_ORIGINS` | the console's address as a JSON list, e.g. `["https://aegis-dev.<domain>"]` |
  | `POSTGRES_HOST` | the RITE PostgreSQL server (not `database`) |
  | `POSTGRES_PORT` | its port, usually `5432` |
  | `POSTGRES_DB` | Aegis's database on it |
  | `POSTGRES_USER` | Aegis's role on it |
  | `POSTGRES_SSLMODE` | `disable`, `require` or `verify-full` |
  | `POSTGRES_SCHEMA` | `aegis_dev` |
  | `KB_DB_NAME` | the same database as `POSTGRES_DB` |
  | `KB_DB_SCHEMA` | `aegis_dev_kb` |
  | `KB_VECTOR_BACKEND` | `pgvector` |
  | `KAFKA_CLUSTER_ID` | dev's 22-character id: keep the one already in GitHub (a new one restarts Kafka empty) |
  | `SDLC_INBOUND_JWKS_URL` | the SDLC gateway's key set, e.g. `https://<sdlc-host>/.well-known/jwks.json` |
  | `SDLC_SERVICE_URL` | the SDLC service's (or gateway's) address; leave it unset until SDLC is deployed |
  | `CONSOLE_BASE_URL` | where people open the console (optional) |

- **No secret is in it.** These 11 stay in OCI Vault and the deploy refuses them in the file:
  `POSTGRES_PASSWORD`, `CORE_DB_PASSWORD`, `KB_DB_PASSWORD`, `KB_MIGRATION_DB_PASSWORD`,
  `DATABASE_URL`, `REDIS_PASSWORD`, `ADMIN_INITIAL_PASSWORD`, `SESSION_SECRET`,
  `ENTRA_CLIENT_SECRET`, `KB_JWT_SECRET`, `SMTP_PASSWORD`.
- **The format:** one `KEY=value` per line, no quotes needed, nothing after the value on the same
  line, `#` for comments. Each setting once in its section: to change a value, edit its line rather
  than adding another (a second line is refused at the deploy, naming both lines).

`dev.env` holds no password, but it does hold internal host names: copy it to the server privately
(e.g. `scp`), and don't commit it.

## Step 5. Encrypt it onto the server (infra, root)

```bash
sudo aegis-settings-edit dev --import ~/dev.env   # the plain copy you copied to your home folder
shred -u ~/dev.env                                # and the laptop's copy too
```

The file on the server, `/etc/aegis/dev.env`, keeps the plain file's name but is always encrypted:
never copy a plain file there. The deploys refuse one; `aegis-settings-edit` says so and how to fix it.

`aegis-settings-edit` reads the key from Vault as the server, refuses lines that aren't `KEY=value`
and any of the 11 secrets, and writes `/etc/aegis/dev.env` (root, readable by the runner: it only
ever reads the encrypted text). Check:

```bash
sudo head -1 /etc/aegis/dev.env          # -----BEGIN AGE ENCRYPTED FILE-----
sudo aegis-settings-edit dev             # opens it decrypted in vi; quit without saving: "no change"
```

## Step 6. Let the cluster write the settings (infra, cluster admin)

```bash
export KUBECONFIG=/u01/k3s/k3s.yaml
sudo -E bash .github/deploy/scripts/make-deployer-all-dev.sh
```

Safe to run again; besides what it did before, it now adds the service account `aegis-settings`, a
Role that may only **update** the Secrets `aegis-config`, `aegis-kb-env` and `aegis-core-env`, and
those three Secrets, empty. Check:

```bash
sudo k3s kubectl -n aegisrite get sa aegis-settings && sudo k3s kubectl -n aegisrite get secret aegis-config
sudo k3s kubectl -n aegisrite auth can-i get secret/aegis-config --as=system:serviceaccount:aegisrite:aegis-settings   # no
```

## Step 7. Point GitHub at the file (GitHub repository admin)

aegisrite-service > **Settings > Environments > dev > Environment variables**:

1. **Add** `SETTINGS_FILE` = `/etc/aegis/dev.env`.
2. **Delete** every variable that is now in the file (everything `dev.env` had). The deploy refuses a
   setting kept in both places and names each one, so anything you miss is listed at step 8.
3. **Delete** `OCI_VAULT_OCID`, `OCI_SECRET_PREFIX` and `OCI_REGION` too: the deploy reads them from
   `/etc/aegis/settings.conf` (step 3) and refuses one kept in both places.
4. **Keep** these; they say where things are, not how Aegis behaves:
   `VAULT_OPTIONAL_SECRETS`, the secret `POSTGRES_CA_PEM`, and the deploy options `K8S_NAMESPACE`, `K8S_STORAGE_CLASS`,
   `AEGIS_INGRESS_HOST`, `K8S_INGRESS_CLASS`, `AEGIS_INGRESS_TLS_SECRET`, `HELM_TIMEOUT`.
   Repository variables (`K8S_API_SERVER`, `K8S_API_CA`, `K8S_DEPLOY_ENABLED`) are untouched.

## Step 8. Deploy and check (Aegis admin)

**Actions > CI-CD > Run workflow**, branch `dev`.

1. In the **deploy dev** job, **Helm upgrade** prints
   `settings ready: the encrypted settings file /etc/aegis/dev.env (… bytes; decrypted in the cluster …)`.
2. The cluster's settings step succeeded:
   ```bash
   sudo k3s kubectl -n aegisrite get events --field-selector involvedObject.name=settings-apply
   sudo k3s kubectl -n aegisrite get secret aegis-config -o jsonpath='{.data}' | head -c 200; echo   # no longer empty
   ```
3. The smoke test passes and the console works as before.

### If the deploy fails

Nothing changed in the running app: the settings step runs before anything is replaced, and Helm
rolls back. The **Helm upgrade** step's log, or the Job's (`sudo k3s kubectl -n aegisrite logs
job/settings-apply`, while it exists), says why:

| Message | Fix |
|---|---|
| `X is a setting, and with SETTINGS_FILE set it belongs in the settings file: delete the variable` | step 7.2: delete that GitHub variable |
| `missing variable X (the settings file)` | add `X=…` with `sudo aegis-settings-edit dev` (the template has it) |
| `X is not a setting .env.example lists (a typo?)` | correct or remove that line |
| `X is a password or token …` | remove it from the file; it belongs in OCI Vault |
| `[aegisrite-service] sets a setting twice; keep one line for each: line N: X (first set on line M)` | delete one of the two lines with `sudo aegis-settings-edit dev` (line numbers count from the top of the whole file) |
| `the settings file can't be opened with the key in OCI Vault` | the file was encrypted to another key: redo step 5 with the right `settings.conf` |
| `the key read from OCI Vault (SETTINGS-AGE-KEY) is not an age key` | step 2: the secret's content must be the whole `age-keygen` file |
| `the settings file /etc/aegis/dev.env … can't be read on this server` | step 5 didn't run, or `/etc/aegis` isn't readable by the runner (step 3) |
| `Secret aegis-config: the Kubernetes API answered 403` / `404` | step 6 didn't run |

Fix it, then run the deploy again.

## Step 9. Undo, if ever needed

Put the variables back in GitHub (`aegis_env.py to-github dev dev.env`, from a decrypted copy) and
delete `SETTINGS_FILE`. The next deploy uses GitHub's variables again; the file, the key and the
service account can stay or be removed.

---

## Afterwards: changing a setting

```bash
sudo aegis-settings-edit dev        # on the dev server: opens the decrypted file in vi; save to re-encrypt
```

Then **Run workflow** on `dev` (or push to `dev`). Only the pods whose settings changed restart,
with two exceptions: a changed `KAFKA_CLUSTER_ID` or `KB_EMBED_MODEL` needs
`sudo k3s kubectl -n aegisrite rollout restart deployment/kafka` (or `deployment/tei`).

- The decrypted text exists only in RAM while the editor is open.
- The previous version stays as `/etc/aegis/dev.env.prev`; for a full history, put `/etc/aegis`
  under etckeeper.
- A new setting added to `.env.example` later shows up in
  [settings-file.example.env](settings-file.example.env); a required one must be added to each
  environment's file before its next deploy, which otherwise stops and names it.

## sit

The same steps on sit's server, with sit's vault, prefix, key (`<sit prefix>SETTINGS-AGE-KEY`),
`--github-env sit`, `/etc/aegis/sit.env`, `make-deployer.sh <sit namespace> sit`, and the GitHub
environment `sit`. Dev's and sit's files and keys are independent: neither can open the other's.
