# Settings for deploying Aegis: GitHub variables and OCI Vault secrets

This page lists every GitHub variable and secret, and every OCI Vault secret, that the CI-CD
workflow (`.github/workflows/ci-cd.yml`) needs to deploy Aegis to Kubernetes. For how the pipeline
works, the self-hosted runner and the one-off steps, see [README.md](README.md).

## How the settings are organised

| Where | Location in GitHub | Used by |
|---|---|---|
| **Repository** | Settings > Secrets and variables > Actions > *Repository* | every deploy |
| **Environment `dev`** | Settings > Environments > `dev` | deploys from the `dev` branch |
| **Environment `sit`** | Settings > Environments > `sit` | deploys from the `sit` branch |

`dev` and `sit` each hold their own copy of every Aegis setting, with their own values.

> **Required for both environments:** under **Deployment branches and tags**, choose **Selected
> branches** and add only the environment's own branch (`dev` → `dev`, `sit` → `sit`). That is
> what keeps the environment's secrets, including its cluster login, away from pull requests and
> other branches ([README.md](README.md#security-model)). In `sit`, also add the **Release
> Approvers** team under **Required reviewers**: a deploy to sit waits for their approval.

**Where does a setting go?** Aegis's passwords, tokens and keys live in **OCI Vault** (section 2),
never in GitHub or in the cluster: each pod reads the ones it needs from Vault when it starts,
signed in as the server (instance principal), and keeps them only in memory. Everything else is a
GitHub **variable**. Putting a password in a variable makes the deploy fail. GitHub keeps only the
secret it may need is the database's CA certificate (and that is public). The registry and the
cluster are signed in to with the jobs' own short-lived GitHub tokens.

**What happens when something is missing:** a missing variable stops the deploy before it changes
anything in the cluster, and the deploy lists every missing name. Example:

```
error: missing variable POSTGRES_HOST (GitHub > Settings > Environments > dev)
```

A secret missing from Vault, or one the server may not read, stops the pod that needs it with exit
code 78 and a line in its log naming the secret (`kubectl -n aegisrite logs deploy/backend`); the
deploy then fails its health check and Helm rolls it back.

**The list comes from `.env.example`.** The pipeline checks GitHub against `.env.example`, so a
setting added there later is picked up with no workflow change.

### The settings file (instead of GitHub's variables)

An environment's settings (everything sections 3 to 5 list as variables) can instead be **one
encrypted file on that environment's own server**, e.g. `/etc/aegis/dev.env` on the dev server
and `/etc/aegis/sit.env` on sit's. Same keys in each (`.env.example`'s list), each with its own
values, each encrypted with its own environment's age key; on the server it is always encrypted,
though it keeps the plain file's name. Passwords, tokens and keys stay in OCI Vault exactly as
section 2 says: the file refuses them.

| | GitHub's variables | The settings file |
|---|---|---|
| Where the values are | GitHub > Settings > Environments > `dev` | `/etc/aegis/dev.env` on the dev server (age, armored) |
| Who changes them | repository admins, in GitHub | root on that server: `sudo aegis-settings-edit dev` |
| Who can read them | that environment's deploy job | nobody without the key; the key is the Vault secret `<prefix>SETTINGS-AGE-KEY`, which only the server's own identity (and so root, and the chart's pods) can read |
| Checked against `.env.example` | by the deploy job, before anything changes | by the chart's hook `settings-apply`, in the cluster, before anything changes |
| What the pods read | ConfigMaps `aegis-config`, `aegis-kb-env`, `aegis-core-env` | Secrets of the same names, written by that hook |

**Switching it on** for an environment: the step-by-step guide
[SETTINGS-FILE-GUIDE.md](SETTINGS-FILE-GUIDE.md); every setting the file holds, with its explanation:
[settings-file.example.env](settings-file.example.env) (generated from `.env.example`; CI keeps it
current). Infra's part is also [SERVER-SETUP.md](SERVER-SETUP.md), step 9. In short: the
age key in Vault, the file on the server, `make-deployer.sh` run again, then the variable
`SETTINGS_FILE` (its path) in that GitHub environment, and the setting variables deleted there. The
deploy refuses a setting that is in both places, naming it, so there is never a doubt which value is used.
`VAULT_OPTIONAL_SECRETS`, `POSTGRES_CA_PEM` and the deploy options (`K8S_*`, `AEGIS_INGRESS_*`,
`HELM_TIMEOUT`) stay in GitHub: they say where things are, not how Aegis behaves. `OCI_VAULT_OCID`,
`OCI_SECRET_PREFIX` and `OCI_REGION` move to the server, in `/etc/aegis/settings.conf` beside the
settings file (SERVER-SETUP.md, step 9), and are deleted from GitHub.

**How it works.** The runner can't reach OCI (SERVER-SETUP.md, step 3), so it never holds the key: it
reads only the ciphertext and puts it in the Helm release. Before every install, upgrade and
rollback, the chart's hook `settings-apply` (a Job in the cluster, as the server) reads the key from
Vault into its memory, decrypts the file, checks it as the deploy checks GitHub's variables, builds
kb's and Core's settings from it, and writes the three Secrets. A missing or misspelt setting, or a
file the key can't open, fails the deploy there, named in the Job's log
(`kubectl -n aegisrite logs job/settings-apply`), before anything changes. A rollback restores the
settings of the release it goes back to. Its service account may update those three Secrets and
nothing else ([make-deployer.sh](scripts/make-deployer.sh)).

**Changing a setting:** `sudo aegis-settings-edit dev` on the dev server, save, then run the dev
deploy (push to `dev`, or **Actions > CI-CD > Run workflow** on `dev`). Pods restart only if the file
changed, except two: a changed `KAFKA_CLUSTER_ID` or `KB_EMBED_MODEL` needs
`kubectl -n aegisrite rollout restart deployment/kafka` (or `deployment/tei`), so editing another
setting never restarts Kafka or reloads the embedding model.

---

## 1. Repository variables and secrets (set once)

| Name | Type | Value |
|---|---|---|
| `K8S_API_CA` | Variable | the cluster's CA, printed by `make-deployer.sh` ([SERVER-SETUP.md](SERVER-SETUP.md), step 7). Needed to deploy, with `K8S_DEPLOY_ENABLED` |
| `K8S_API_SERVER` | Variable, optional | the k3s API server as the runner reaches it; default `https://127.0.0.1:6443` |
| `K8S_DEPLOY_ENABLED` | Variable | the environments to deploy, e.g. `dev` or `dev sit`. Not set: images are published, nothing is deployed (see section 3) |

**The registry needs nothing.** The images go to GitHub's container registry (GHCR), as the private
package `ghcr.io/<owner>/aegisrite-service` with the tags `backend-<sha>` and `kb-<sha>`. The
`publish` job pushes with its own `GITHUB_TOKEN`, and each deploy job lets the cluster pull with its
own (valid only while that job runs): there is no registry account, token or secret to keep or renew.

---

## 2. Secrets: in OCI Vault (one set for `dev`, another for `sit`)

Each secret's name in Vault is the environment's prefix (the RITE convention `<CDB>-<PDB>-`, the
variable `OCI_SECRET_PREFIX`) followed by the name below. List the names an environment needs with:

```bash
python3 .github/deploy/scripts/aegis_env.py vault-names --prefix CDB1-AEGISDEV-
```

### Required

| Vault name (after the prefix) | What it is | How to make it |
|---|---|---|
| `POSTGRES-PASSWORD` | password of Aegis's database login (`POSTGRES_USER`) | from the DBA |
| `KB-DB-PASSWORD` | password of the knowledge base's login (`KB_DB_USER`) | from the DBA |
| `CORE-DB-PASSWORD` | password of Core's (Temporal's) own PostgreSQL in the cluster; set once, it creates the database with it | any new random value |
| `REDIS-PASSWORD` | password of the in-cluster Redis | any new random value |
| `SESSION-SECRET` | signs sign-in cookies | 32+ random characters: `openssl rand -base64 48` |
| `KB-JWT-SECRET` | signs the backend's calls to the knowledge base (and so the products each call may see) | 32+ random characters, as above |
| `ADMIN-INITIAL-PASSWORD` | the first Admin's password; works once, then the Admin must change it | any strong password |
| `INTEGRATIONS-KEY` | encrypts the saved secrets of System Maps, AI models, action endpoints and email settings in the database, and seals approvals | `python3 -c "import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"` |
| `ACTION-SIGNING-KEY` | the Ed25519 key that signs action tokens (the whole PEM file) | `openssl genpkey -algorithm ed25519` |

Make them in OCI Cloud Shell and pipe each value straight into Vault, so no copy is left on a
laptop. `INTEGRATIONS-KEY` and `ACTION-SIGNING-KEY` become files in the pod's memory
(`/run/secrets/aegis`, `INTEGRATION_KEYS_FILE` and `ACTION_SIGNING_KEY_FILE`); the others become
environment variables of the process that needs them.

> **`INTEGRATIONS-KEY` must never change** once an environment is in use: it decrypts what is
> already saved in that environment's database, and seals its approvals. Replace it and every saved
> secret must be entered again. Vault keeps every version of a secret, so one overwritten by
> mistake can be brought back. Give `dev` and `sit` different values for every secret.

With `APP_ENV=production`, the app refuses to start if any of `SESSION-SECRET`, `KB-JWT-SECRET`,
`POSTGRES-PASSWORD` or `ADMIN-INITIAL-PASSWORD` is still a value from `.env.example`.

### Optional

Add one to Vault **and** name it in the variable `VAULT_OPTIONAL_SECRETS` (space-separated setting
names, e.g. `ENTRA_CLIENT_SECRET SMTP_PASSWORD`); a secret not named there is passed as empty.

| Vault name (after the prefix) | Setting | Needed when |
|---|---|---|
| `KB-MIGRATION-DB-PASSWORD` | `KB_MIGRATION_DB_PASSWORD` | a separate login runs the knowledge base's migrations (`KB_MIGRATION_DB_USER`). Not needed when one login owns kb's tables and runs it (`KB_MIGRATION_DB_USER` = `KB_DB_USER`): its migrations then use `KB-DB-PASSWORD`. |
| `ENTRA-CLIENT-SECRET` | `ENTRA_CLIENT_SECRET` | Microsoft sign-in is on (`SIGN_IN_METHODS` includes `microsoft`) |
| `SMTP-PASSWORD` | `SMTP_PASSWORD` | email notifications need an SMTP login (it can also be set later in the console) |
| `DATABASE-URL` | `DATABASE_URL` | you'd rather give one full database URL than the separate `POSTGRES_*` parts |

### Where the secrets are (environment variables)

| Variable | Value |
|---|---|
| `OCI_VAULT_OCID` | the vault's OCID (required) |
| `OCI_SECRET_PREFIX` | the prefix of every name above, e.g. `CDB1-AEGISDEV-` |
| `OCI_REGION` | the vault's region; leave out when it is the server's own |
| `VAULT_OPTIONAL_SECRETS` | the optional secrets above that are set, by setting name |

With the settings file (see *How the settings are organised*), the first three are not GitHub variables: they are in
`/etc/aegis/settings.conf` on the server, and the deploy refuses one set in both places.

**What the server needs in OCI:** a dynamic group matching the server, and the policy
`allow dynamic-group <group> to read secret-bundles in compartment <compartment> where target.vault.id = '<vault OCID>'`.
In the cluster, only Aegis's pods that read Vault can reach the server's metadata service (which
signs them in); Kafka, OPA, TEI and Qdrant can't (NetworkPolicy `no-instance-metadata`). The
self-hosted runner's user is blocked from it on the server itself ([README.md](README.md)).

**Changing a secret:** change it in Vault, then restart the pods that read it
(`kubectl -n aegisrite rollout restart deployment`). A secret is read only when a pod starts.

### GitHub secrets of the environment

| Secret | What it is |
|---|---|
| `POSTGRES_CA_PEM` | optional: with `POSTGRES_SSLMODE=verify-full`, the database server's CA certificate (also set `POSTGRES_SSLROOTCERT=/run/secrets/db/ca.pem`). It is public; it goes into the ConfigMap `aegis-db-ca`. |

There is no cluster login to store: a deploy signs in to k3s with GitHub's OIDC token
([SERVER-SETUP.md](SERVER-SETUP.md), step 2). The cluster's address and CA are repository
variables, both public:

| Repository variable | Value |
|---|---|
| `K8S_API_SERVER` | the k3s API server as the runner reaches it; default `https://127.0.0.1:6443` |
| `K8S_API_CA` | the cluster's CA, the line `make-deployer.sh` prints |

> Never put the cluster's admin kubeconfig in GitHub or on the runner's user. The deploy warns if
> its sign-in has cluster-wide rights.

The deploy job receives only `POSTGRES_CA_PEM` of the GitHub secrets. The settings check fails if
the workflow passes any of the secrets that live in Vault.

---

## 3. Environment variables that must be set for your servers

`.env.example` was written for Docker on a laptop. On Kubernetes, the values below must change.
Everything else can stay as in `.env.example` (section 5).

| Variable | Set to |
|---|---|
| `POSTGRES_HOST` | your PostgreSQL server's host name or IP |
| `POSTGRES_PORT` | its port (usually `5432`) |
| `POSTGRES_DB` | Aegis's database on it |
| `POSTGRES_USER` | Aegis's role on it |
| `POSTGRES_SSLMODE` | `disable`, `require` or `verify-full` |
| `APP_ENV` | `development` for dev, or `production` (refuses the example passwords) |
| `ADMIN_EMAIL`, `ADMIN_NAME` | the first Admin, added when the environment starts with none |
| `CORS_ALLOWED_ORIGINS` | the console's address as a JSON list, e.g. `["https://aegis-dev.example.com"]` |
| `KAFKA_CLUSTER_ID` | any 22-character id (letters and digits); different for dev and sit |
| `KB_VECTOR_BACKEND` | `pgvector`: the vectors live in the knowledge base's PostgreSQL database, and Qdrant isn't deployed. Leave `KB_QDRANT_BASE_URL` as it is; with pgvector it isn't used. (`qdrant` works too, with `qdrant.enabled: true` in the values file.) |
| `SDLC_INBOUND_JWKS_URL` | where the SDLC service (or its gateway) publishes its key set, e.g. `https://<sdlc-host>/.well-known/jwks.json`. The default `http://sdlc-api:8000/…` doesn't exist in this cluster: the SDLC services are deployed by their own pipelines. Only used once code fixes are on. |
| `SDLC_SERVICE_URL` | the SDLC service's (or gateway's) address. Leave it out until it's deployed; code fixes stay off until then. |
| `CONSOLE_BASE_URL` | where people open the console (deployed by aegisrite-web's pipeline); used for the "Open in Aegis" links in Teams cards and emails (optional) |

**One PostgreSQL database for every environment, one schema each:**

| Variable | dev | sit |
|---|---|---|
| `POSTGRES_SCHEMA` | `aegis_dev` | `aegis_sit` |
| `KB_DB_SCHEMA` | `aegis_dev_kb` | `aegis_sit_kb` |
| `KB_DB_NAME` | the same database as `POSTGRES_DB` | the same |

Before the first deploy, the DBA creates the schemas and logins on that server, and the `vector`
extension (in `public`) for the knowledge base, with `KB_VECTOR_BACKEND=pgvector`
([docs/external-database.md](../../docs/external-database.md)). The server must also accept
connections from the cluster's pods (firewall, `pg_hba.conf`). Core (Temporal) needs nothing there:
its databases (`CORE_DB`, `CORE_VISIBILITY_DB`) are on its own PostgreSQL in the cluster
(`core-db`), which creates them.

### Deploy options (optional variables)

| Variable | Default | Effect |
|---|---|---|
| `K8S_NAMESPACE` | `aegisrite` for dev; `aegis-sit` for sit until decided | the Kubernetes namespace (an environment variable, so sit's can differ) |
| `K8S_STORAGE_CLASS` | the cluster's default | the StorageClass for every volume |
| `AEGIS_INGRESS_HOST` | none (no ingress) | the host name for the backend's `/api`, `/.well-known` and `/health` |
| `K8S_INGRESS_CLASS` | the cluster's default | the ingress class, e.g. `nginx` or `traefik` |
| `AEGIS_INGRESS_TLS_SECRET` | none | a TLS Secret in the namespace for that host |
| `HELM_TIMEOUT` | `30m` | how long Helm waits for every pod to become healthy before rolling back |
| `K8S_DEPLOY_ENABLED` | none (nothing deploys) | repository variable: the environments to deploy, e.g. `dev` or `dev sit`. Pushes to an environment not named still test, scan and publish its images, and stay green. Remove a name to stop deploying there. |

**When deploying starts:** when it is switched on. Every push to `dev` or `sit` publishes its images
to GHCR; it also deploys once the repository variable `K8S_DEPLOY_ENABLED` names that environment
and there is somewhere to deploy to. Until then it ends green with a notice saying what is missing:
- **the server** (both environments): the repository variable `K8S_API_CA` (from
  `make-deployer.sh`, the last step of [SERVER-SETUP.md](SERVER-SETUP.md));
- **the environment itself** (each separately): its variables `OCI_VAULT_OCID` and `POSTGRES_HOST`,
  or with the settings file only `SETTINGS_FILE` (the vault is then in the server's `settings.conf`).
  So `sit` can be set up after `dev`; its pushes end green with "sit isn't set up yet" until then.

---

## 4. Environment variables you can leave out

GitHub can't store an empty value. These settings are empty in `.env.example`, so you can leave
them out of GitHub, and the pods get them as empty, just as `.env` would. Add one when you use the
feature.

**Database**

| Variable |
|---|
| `POSTGRES_SSLROOTCERT` |

**Microsoft Entra ID**

| Variable |
|---|
| `ENTRA_TENANT_ID` |
| `ENTRA_CLIENT_ID` |
| `ENTRA_REDIRECT_URI` |

**SDLC service: what Aegis calls**

| Variable |
|---|
| `SDLC_SERVICE_URL` |

**Knowledge base**

| Variable |
|---|
| `KB_PLUGINS` |

**System Map integrations**

| Variable |
|---|
| `INTEGRATION_HTTP_ALLOWED_HOSTS` |
| `CONSOLE_BASE_URL` |
| `SMTP_HOST` |
| `SMTP_USERNAME` |
| `SMTP_FROM` |
| `SMTP_RECIPIENTS` |

**Observability**

| Variable |
|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` |

These are commented out in `.env.example`; add them only to use what they describe there:

**Built-in or external PostgreSQL**

| Variable | Example shown in .env.example |
|---|---|
| `CORE_DB_USER` | `temporal` (on Kubernetes: the login Core's own PostgreSQL is created with) |
| `CORE_SKIP_DB_CREATE` | `true` (not used on Kubernetes: Core creates its databases on its own PostgreSQL) |
| `KB_DB_USER` | `aegis_kb` |
| `KB_MIGRATION_DB_USER` | *(empty)* |

**SDLC service: what Aegis accepts**

| Variable | Example shown in .env.example |
|---|---|
| `SDLC_INBOUND_ISSUER` | *(empty)* |
| `SDLC_INBOUND_AUDIENCE` | *(empty)* |

---

## 5. All environment variables and their `.env.example` values

Every variable must exist in `dev` and in `sit`. The **Value in .env.example** column already
works in the cluster, unless section 3 says otherwise. The in-cluster addresses (`redis`,
`kafka:29092`, `core:7233`, `http://opa:8181`, `http://kb-api:8000`, `http://tei:80`) are the
Kubernetes Service names the Helm chart creates. `http://qdrant:6333` is only used when Qdrant is
turned on.

**Application**

| Variable | Value in .env.example | |
|---|---|---|
| `APP_ENV` | `development` | **change: section 3** |
| `DEBUG` | `false` |  |
| `LOG_LEVEL` | `INFO` |  |
| `LOG_FORMAT` | `json` |  |
| `CORS_ALLOWED_ORIGINS` | `["http://localhost:5173","http://127.0.0.1:5173"]` | **change: section 3** |

**Database**

| Variable | Value in .env.example | |
|---|---|---|
| `POSTGRES_USER` | `aegis` | **change: section 3** |
| `POSTGRES_DB` | `aegis` | **change: section 3** |
| `POSTGRES_HOST` | `database` | **change: section 3** |
| `POSTGRES_PORT` | `5432` | **change: section 3** |
| `POSTGRES_SSLMODE` | `disable` | **change: section 3** |

**Built-in or external PostgreSQL**

| Variable | Value in .env.example | |
|---|---|---|
| `DB_POOL_SIZE` | `10` |  |
| `DB_MAX_OVERFLOW` | `20` |  |

**Redis**

| Variable | Value in .env.example | |
|---|---|---|
| `REDIS_HOST` | `redis` |  |
| `REDIS_PORT` | `6379` |  |
| `REDIS_DB` | `0` |  |
| `REDIS_TIMEOUT_MS` | `2000` |  |

**Signing in**

| Variable | Value in .env.example | |
|---|---|---|
| `SIGN_IN_METHODS` | `["password"]` |  |
| `ADMIN_EMAIL` | `admin@aegis.local` | **change: section 3** |
| `ADMIN_NAME` | `Aegis Admin` | **change: section 3** |
| `PASSWORD_MIN_LENGTH` | `12` |  |
| `PASSWORD_LINK_HOURS` | `24` |  |
| `SIGN_IN_MAX_FAILURES` | `5` |  |
| `SIGN_IN_LOCK_MINUTES` | `15` |  |

**Console sign-in sessions**

| Variable | Value in .env.example | |
|---|---|---|
| `SESSION_COOKIE_SECURE` | `true` |  |
| `SESSION_IDLE_MINUTES` | `30` |  |
| `SESSION_ABSOLUTE_HOURS` | `12` |  |
| `STEP_UP_MINUTES` | `15` |  |
| `STEP_UP_FOR_SSO` | `false` |  |

**Executor**

| Variable | Value in .env.example | |
|---|---|---|
| `ACTION_SIGNING_KEY_FILE` | `/run/secrets/aegis/action-signing.pem` |  |
| `ACTION_SIGNING_KEY_ID` | `aegis-local-1` |  |
| `ACTION_MAX_RUNTIME_SECONDS` | `600` |  |
| `APPROVAL_ESCALATE_HOURS` | `4` |  |
| `APPROVAL_EXPIRE_HOURS` | `24` |  |

**SDLC service: what Aegis accepts**

| Variable | Value in .env.example | |
|---|---|---|
| `SDLC_INBOUND_JWKS_URL` | `http://sdlc-api:8000/.well-known/jwks.json` | **change: section 3** |
| `SDLC_INBOUND_SKEW_SECONDS` | `30` |  |
| `SDLC_INBOUND_MAX_LIFETIME_SECONDS` | `60` |  |
| `SDLC_INBOUND_JWKS_CACHE_SECONDS` | `300` |  |
| `SDLC_INBOUND_MAX_BODY_BYTES` | `2097152` |  |
| `SDLC_LLM_CALLS_PER_MINUTE` | `60` |  |

**SDLC service: what Aegis calls**

| Variable | Value in .env.example | |
|---|---|---|
| `SDLC_CLIENT_ID` | `aegis` |  |
| `SDLC_SERVICE_ID` | `aegis-sdlc` |  |
| `SDLC_TIMEOUT_SECONDS` | `10` |  |
| `SDLC_SUBMIT_MAX_ATTEMPTS` | `8` |  |
| `SDLC_WATCH_SECONDS` | `604800` |  |
| `SDLC_WATCH_CHECK_SECONDS` | `86400` |  |
| `SDLC_REPOSITORIES` | `{}` |  |

**Event bus**

| Variable | Value in .env.example | |
|---|---|---|
| `EVENT_CONSUMER_ENABLED` | `true` |  |
| `KAFKA_BOOTSTRAP_SERVERS` | `kafka:29092` |  |
| `KAFKA_CLUSTER_ID` | `aegisLocalKafka0000001` | **change: section 3** |
| `DETECTIONS_TOPIC` | `aegis.detections` |  |
| `CONSUMER_GROUP_ID` | `aegis-core-workers` |  |
| `KAFKA_TOPIC_PARTITIONS` | `3` |  |
| `KAFKA_TOPIC_REPLICATION` | `1` |  |
| `SIGNALS_RAW_TOPIC_PREFIX` | `signals.raw` |  |
| `SIGNALS_NORM_TOPIC_PREFIX` | `signals.norm` |  |
| `SIGNALS_DLQ_TOPIC_PREFIX` | `signals.dlq` |  |
| `CANDIDATES_TOPIC_PREFIX` | `candidates` |  |
| `SIGNALS_RAW_RETENTION_HOURS` | `24` |  |
| `SIGNALS_NORM_RETENTION_HOURS` | `168` |  |

**Signal sources**

| Variable | Value in .env.example | |
|---|---|---|
| `SIGNALS_STATE_DIR` | `/var/lib/aegis-signals` |  |
| `SIGNALS_METRICS_PORT` | `9465` |  |
| `SIGNALS_SOURCES_REFRESH_SECONDS` | `10` |  |
| `PROBE_FAILURES_BEFORE_INCIDENT` | `1` |  |
| `DB_SLOW_FACTOR` | `3` |  |
| `DB_SLOW_MIN_EXTRA_MS` | `100` |  |
| `DB_SLOW_PROBES` | `3` |  |
| `DB_POOL_WARN_PCT` | `85` |  |
| `COMMENTARY_EVERY_MINUTES` | `30` |  |
| `SHIFT_REPORT_EVERY_HOURS` | `8` |  |
| `SECURITY_SWEEP_MINUTES` | `15` |  |
| `SECURITY_SIGN_IN_FAILURES` | `20` |  |
| `SECURITY_LINES_PER_SWEEP` | `20000` |  |
| `ASK_TURN_SECONDS` | `90` |  |
| `ASK_MAX_TOOL_STEPS` | `4` |  |
| `SIGNALS_DEDUPE_MINUTES` | `10` |  |
| `SIGNALS_INGEST_GROUP` | `aegis-signals-ingest` |  |
| `SIGNALS_PREFILTER_GROUP` | `aegis-signals-prefilter` |  |
| `SIGNALS_RULES_REFRESH_SECONDS` | `60` |  |
| `SIGNAL_LINES_RETENTION_HOURS` | `96` |  |
| `SIGNAL_LINES_FLUSH_SECONDS` | `2` |  |
| `SIGNAL_LINES_BUFFER` | `20000` |  |
| `DETECTION_AGENT_TIMEOUT_SECONDS` | `30` |  |
| `CANDIDATES_CONSUMER_GROUP` | `aegis-detection` |  |
| `SUSPECTED_CONFIDENCE_BELOW` | `0.75` |  |
| `APPROVAL_ROLES` | `Admin,Operator,OnCall,SecOps,CodeOwner` |  |
| `SOLUTION_BUDGET_SECONDS` | `90` |  |
| `DIAGNOSE_SECONDS` | `90` |  |
| `VERIFY_WINDOW_SECONDS` | `600` |  |
| `VERIFY_MODEL_SECONDS` | `30` |  |
| `REMEDIATION_FIT_SECONDS` | `20` |  |
| `SOLUTION_MIN_CITATIONS` | `2` |  |
| `SOLUTION_MAX_TOOL_STEPS` | `6` |  |
| `CHAT_TURN_SECONDS` | `60` |  |
| `CHAT_MAX_TOOL_STEPS` | `5` |  |
| `DISMISSAL_REVIEW_CRON` | `0 6 * * 1` |  |
| `REVIEW_CONFIDENCE_BELOW` | `0.9` |  |
| `REVIEW_RANDOM_SAMPLE` | `20` |  |
| `OVERSIGHT_REVIEWS_PER_HOUR` | `120` |  |
| `OVERSIGHT_REVIEW_SECONDS` | `45` |  |
| `AUDIT_REVIEW_CRON` | `0 6 * * 1` |  |
| `AUDIT_REVIEW_SAMPLE` | `20` |  |

**Knowledge base**

| Variable | Value in .env.example | |
|---|---|---|
| `KB_BASE_URL` | `http://kb-api:8000` |  |
| `KB_JWT_ISSUER` | `aegis-api` |  |
| `KB_JWT_AUDIENCE` | `aegis-kb` |  |
| `KB_TIMEOUT_SECONDS` | `3` |  |
| `KB_ENV` | `local` |  |
| `KB_LOG_LEVEL` | `INFO` |  |
| `KB_QDRANT_BASE_URL` | `http://qdrant:6333` |  |
| `KB_EMBED_BASE_URL` | `http://tei:80` |  |
| `KB_DB_NAME` | `aegis_kb` |  |
| `KB_EMBED_MODEL` | `BAAI/bge-m3` |  |
| `KB_EMBED_VERSION` | `1` |  |
| `KB_EMBED_DIM` | `1024` |  |
| `KB_MIN_DENSE_SCORE` | `0.45` |  |
| `KB_RERANK_ENABLED` | `false` |  |
| `KB_VECTOR_BACKEND` | `qdrant` | **change: section 3** |
| `KB_EMBED_BACKEND` | `tei` |  |
| `KB_RERANK_BACKEND` | `tei` |  |
| `KB_OBJECT_BACKEND` | `local` |  |
| `NEW_ERROR_LOOKBACK_HOURS` | `24` |  |
| `NEW_ERROR_MIN_LINES` | `3` |  |
| `RATE_SPIKE_FACTOR` | `3` |  |
| `RATE_SPIKE_MIN_PER_MINUTE` | `10` |  |
| `SILENCE_SECONDS` | `120` |  |
| `ANOMALY_MIN_BASELINE_DAYS` | `3` |  |
| `ANOMALY_PERSIST_MINUTES` | `10` |  |
| `ANOMALY_GROUP_MINUTES` | `30` |  |
| `ANOMALY_STORM_COUNT` | `10` |  |
| `ANOMALY_STORM_MINUTES` | `60` |  |
| `ANOMALY_TICK_SECONDS` | `10` |  |
| `ANOMALY_FLUSH_SECONDS` | `60` |  |

**System Map integrations**

| Variable | Value in .env.example | |
|---|---|---|
| `INTEGRATION_KEYS_FILE` | `/run/secrets/aegis/integrations.key` |  |
| `NOTIFY_CODE_FIX_PR_READY` | `true` |  |
| `NOTIFY_CODE_FIX_ENVIRONMENT_ISSUE` | `true` |  |
| `NOTIFY_CODE_FIX_QUESTION` | `true` |  |
| `NOTIFY_CODE_FIX_FAILED` | `true` |  |
| `NOTIFY_WATCH_CLOSED` | `true` |  |
| `NOTIFY_WATCH_REOPENED` | `true` |  |
| `SMTP_PORT` | `587` |  |
| `SMTP_SECURITY` | `STARTTLS` |  |

**AI models**

| Variable | Value in .env.example | |
|---|---|---|
| `LLM_BREAKER_FAILURES` | `3` |  |
| `LLM_BREAKER_SECONDS` | `60` |  |

**Decision gate**

| Variable | Value in .env.example | |
|---|---|---|
| `OPA_URL` | `http://opa:8181` |  |
| `OPA_TIMEOUT_MS` | `2000` |  |

**Core (Temporal)**

| Variable | Value in .env.example | |
|---|---|---|
| `CORE_HOST` | `core:7233` |  |
| `CORE_NAMESPACE` | `default` |  |
| `CORE_DB` | `temporal` |  |
| `CORE_VISIBILITY_DB` | `temporal_visibility` |  |

**Worker**

| Variable | Value in .env.example | |
|---|---|---|
| `WORKER_METRICS_PORT` | `9464` |  |
| `HEARTBEAT_INTERVAL_SECONDS` | `60` |  |

**Observability**

| Variable | Value in .env.example | |
|---|---|---|
| `OTEL_SERVICE_NAME` | `aegis` |  |

---

## 6. Settings not used on Kubernetes

These are in `.env.example` for Docker or the test suites only. Don't add them to GitHub; the
upload script below skips them too.

**The console**

| Setting |
|---|
| `AEGIS_WEB_DIR` |

**Host ports for the containers**

| Setting |
|---|
| `FRONTEND_PORT` |
| `BACKEND_PORT` |
| `POSTGRES_HOST_PORT` |

**Built-in or external PostgreSQL**

| Setting |
|---|
| `COMPOSE_PROFILES` |

**Redis**

| Setting |
|---|
| `REDIS_HOST_PORT` |

**Event bus**

| Setting |
|---|
| `KAFKA_PORT` |
| `KAFKA_UI_PORT` |

**Knowledge base**

| Setting |
|---|
| `KB_TEI_MEM` |
| `KB_HOST_PORT` |
| `QDRANT_HOST_PORT` |

**Decision gate**

| Setting |
|---|
| `OPA_PORT` |

**Core (Temporal)**

| Setting |
|---|
| `CORE_GRPC_PORT` |
| `CORE_UI_PORT` |

**SDLC service (deployed separately)**

| Setting |
|---|
| `SDLC_DB_NAME` |
| `SDLC_DB_PASSWORD` |
| `SDLC_SANDBOX_TOKEN` |
| `SDLC_APP_ENV` |
| `SDLC_HOST_PORT` |
| `SDLC_REDIS_DB` |
| `SDLC_AEGIS_BASE_URL` |
| `SDLC_AEGIS_JWKS_URL` |
| `SDLC_AEGIS_WEBHOOK_URL` |
| `SDLC_GITHUB_APP_ID` |
| `SDLC_GITHUB_APP_PRIVATE_KEY_FILE` |
| `SDLC_GITHUB_WEBHOOK_SECRET` |
| `SDLC_GITHUB_API_URL` |
| `SDLC_GITHUB_DRAFT_PR` |
| `SDLC_GITHUB_PR_LABELS` |
| `SDLC_GITHUB_REQUIRE_PROTECTED_BASE` |
| `SDLC_GITHUB_REVIEW_TRIGGERS_REWORK` |

**The console**

| Setting |
|---|
| `AEGIS_IMAGE_REGISTRY` |
| `AEGIS_WEB_IMAGE_REGISTRY` |
| `AEGIS_IMAGE_TAG` |
| `AEGIS_WEB_IMAGE_TAG` |

**Built-in or external PostgreSQL**

| Setting |
|---|
| `DB_ADMIN_USER` |
| `DB_ADMIN_PASSWORD` |
| `SDLC_DB_USER` |

**Tests**

| Setting |
|---|
| `TEST_DATABASE_URL` |
| `TEST_REDIS_URL` |

**Signing in**

| Setting |
|---|

**SDLC service (deployed separately)**

| Setting |
|---|
| `SDLC_PUBLIC_API_CONTEXT` |
| `SDLC_PUBLIC_API_HOST_PORT` |
| `SDLC_PUBLIC_API_REDIS_DB` |
| `SDLC_PUBLIC_API_DAILY_PR_LIMIT` |
| `SDLC_SERVICE_DIR` |

---

## 7. Uploading the variables with one command

You don't have to type each variable into GitHub by hand. Write the values in a local file and
upload it:

```bash
# 1. Start from the example and change what section 3 lists (never commit this file).
cp .env.example .env.dev

# 2. Preview, then upload.
python3 .github/deploy/scripts/aegis_env.py to-github dev .env.dev --dry-run
python3 .github/deploy/scripts/aegis_env.py to-github dev .env.dev
```

Repeat with `.env.sit` and `sit`. Add `--db-ca ca.pem` to upload `POSTGRES_CA_PEM`.

The script:

- creates the GitHub Environment if it doesn't exist;
- uploads every setting that is not secret as a **variable**;
- never uploads a password, token or key: it lists the ones in the file with their Vault names,
  to put in Vault yourself (section 2);
- skips empty values (section 4) and settings Kubernetes doesn't use (section 6), and lists what
  it skipped.

It needs the [GitHub CLI](https://cli.github.com/), signed in with `gh auth login` by someone
with admin access to the repository. Run it again whenever a value changes. The next deploy picks
the change up and restarts the pods. Then set `OCI_VAULT_OCID`, `OCI_SECRET_PREFIX` and, if used,
`OCI_REGION` and `VAULT_OPTIONAL_SECRETS` (section 2).

`K8S_API_CA` (section 1, printed by `make-deployer.sh`) is set by hand, once.

---

## 8. Checklist before the first deploy

- [ ] The server set up by infra ([SERVER-SETUP.md](SERVER-SETUP.md)): k3s with GitHub's sign-in trusted, the nftables rule, nginx, the runner of each repository (label `aegis-dev`, no kubeconfig for its user), and `make-deployer.sh` run for `aegisrite dev`, once for each repository
- [ ] Repository variables `K8S_API_SERVER` and `K8S_API_CA` (printed by `make-deployer.sh`)
- [ ] Repository variable `K8S_DEPLOY_ENABLED` = `dev` when dev should deploy (until then pushes only publish images)
- [ ] The exceptions to the RITE application server standard approved ([EXCEPTIONS.md](EXCEPTIONS.md))
- [ ] Environments `dev` and `sit`, each limited to its own branch under **Deployment branches and tags**; `sit` with **Release Approvers** as required reviewers ([README.md](README.md), step 3)
- [ ] OCI: a dynamic group for the server and the policy that lets it read the vault's secret bundles (section 2)
- [ ] OCI Vault: the nine required secrets of section 2 for `dev` (`vault-names` lists them), and any optional ones named in `VAULT_OPTIONAL_SECRETS`
- [ ] `dev`: the variables `OCI_VAULT_OCID` and `OCI_SECRET_PREFIX` (with the settings file: in `/etc/aegis/settings.conf` instead)
- [ ] `dev`: the variables of section 3 (`KB_VECTOR_BACKEND=pgvector`, `POSTGRES_SCHEMA`, `KB_DB_SCHEMA`), plus the rest of section 5
- [ ] `sit`: the same, with its own values, its own Vault secrets (another prefix)
- [ ] The DBA has made each environment's schemas and logins, and the `vector` extension; the server accepts connections from the cluster
- [ ] `dev` and `sit` branches protected: changes through a pull request with `ci-ok` passing; `sit` also reviewed by Release Approvers
- [ ] `main`: `ci-ok` is the required status check
- [ ] If the runner's GitHub token is a fine-grained personal token: a reminder of its expiry date (a GitHub App's key doesn't expire)
