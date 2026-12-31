# The System Map as the place integrations are set up: analysis

Status: **decided 17 Oct 2026; the editor is to be prototyped before it's built.** It replaces story C-05 (a topology file in the pack)
and changes C-06 and decision C8.

User's answers (17 Oct):
- **One map per environment**, not one per product with settings per environment. Section 2 changes to match.
- **Draft, test connection, then save.** A changed connection can't be saved until its test passes. Saving makes it live, versioned
  and audited.
- **No second Admin** for any change.
- **Start from an empty map.** There is no `import-env` command and no pack template.
- **The palette has every common entity Aegis needs**, each with every setting it needs to work (section 1). The map shows which of
  those Aegis still lacks.

## What was asked

1. "Everything required for third-party services comes from the database and is set up using the System Map." This covers Loki
   log sources, AI model providers, product action endpoints, the knowledge base service, and the other integrations too.
2. "The System Map will be built by an Admin, dynamically": they drag components onto it and connect them.
3. Loki is one of the components on the map, set up there like any other.

So the System Map becomes two things: the live picture of a product's systems, and the one place Aegis's connections to them are
configured. This replaces the per-product `.env` blocks (`RITESYNC_<ENV>_LOKI_*`, `LLM_*`, `KB_*`, the action endpoint settings)
and decision G17's "`.env` now, database later". The database half comes now.

## What has to stay in `.env`

Some settings can't come from the database, because Aegis needs them before it can read the database or sign anyone in:

| Stays in `.env` | Why |
|---|---|
| Postgres, Redis, Kafka, Temporal (Core), OPA addresses and passwords | Aegis's own infrastructure: needed to start at all |
| Entra sign-in (`ENTRA_*`), `SESSION_SECRET`, `JWT_SECRET` | Needed to sign in the Admin who builds the map |
| `INTEGRATION_KEYS_FILE` (new) | The key that encrypts the secrets in the database; it can't be stored next to them |
| Ports, log levels, timeouts and limits that are Aegis's own behaviour | Not about a third party |

Everything else, every address and credential of something outside Aegis, moves to the map. The plan rule changes from "config from
`.env` only" to "**Aegis's own infrastructure from `.env`; every third party from the database, set up on the System Map**".

## Recommended design

### 1. Component types are defined in code; components are data

An Admin picks components from a **palette of types**. Each type is defined once in code, with:
- the settings fields it needs, for example Loki's URL, selector, auth kind, tenant and token;
- which fields are secret;
- how to test a connection;
- what Aegis does with it (its **capabilities**).

| Type | Settings (secret in **bold**) | Capability |
|---|---|---|
| Loki | URL, selector, auth (none/bearer/basic), tenant, **token or password**, how often to read, Grafana link, "replays judge new errors by this environment" | Log source: the signals service reads it (one per map) |
| Frontend | The address people open, optional log names and rules, probe interval | Monitored: probed; status from its probe, logs and incidents |
| Backend service | The log `component` names it logs under, the fault rules about it, an optional health URL, probe interval | Monitored: status from its logs, incidents and probe |
| Application service | What it covers (frontend and backend, backend only, backend and database, all three), log names, rules, an optional health URL | Monitored, as one box for whatever it covers |
| Database (Oracle, MSSQL, Postgres, Fabric, MySQL) | Name, engine, rules, host and port, database, read-only user and **password** (PostgreSQL and Oracle are signed in to; the others are checked by port) | Monitored |
| Message bus (Kafka) | Name, brokers, consumer group and its most allowed lag, security (plaintext or SASL_SSL), SASL user and **password**, rules | Monitored: probed, and its lag watched |
| File staging (SFTP) | Name, host (probed), rules about it | Monitored |
| External system (for example Fusion Cloud BIP) | Name, rules about it, an optional status URL (probed) | Monitored |
| Action endpoint | Base URL, whether it is the product or a mock of it, authentication besides the signed token (none, an **API key** in a header, or **mutual TLS**), timeout | Approved actions are sent here, per environment (M-06, M-11) |

| Knowledge base | none: Aegis's own service, set up in `.env` | Shown by its health check |
| Microsoft Teams | **Webhook URL**, channel, lowest priority to notify | Alerts and approval cards |
| Email (SMTP) | Host, port, security, user, **password**, from, to | Alerts by email |
| Grafana | Base URL, **service account token**, organisation | Dashboard links from incidents |
| Ticketing (ServiceNow or Jira) | Kind, base URL, user, **API token**, group or project | Incidents raised as tickets |
| Aegis | none (always present, can't be removed) | Its status comes from the agents' heartbeats |

Types live in code because each one needs code behind it: a connector, a test, a client. Admins can't invent a type the backend
can't use. A new kind of integration is a new type, added in a release.

**Ask Aegis helps set it up (story C-11).** In the map editor an Admin can ask Aegis how to set something up, or to help
draw the map. Its tools read the box types, the map as it stands (the draft, else the saved map), what stops the draft from
being saved, and the log names no box lists; a secret is only ever said to be set or not. An answer may carry up to three
proposals (add boxes, set settings, place log names, connect boxes). Each is made concrete against the map (names resolved,
new boxes placed) and checked as a map document before it is shown; secrets and settings a type doesn't have are left out, and
a proposal that doesn't hold is dropped with a note. The Admin applies one to the draft; testing and saving stay theirs.

**An environment's own settings (story M-11).** Besides its map, an environment has two settings an Admin changes from its
setup page (`PATCH /api/v1/products/{product}/environments/{environment}`, a recent sign-in, a reason, audited):

- **Its mode.** Shadow (nothing runs), Supervised (every action needs an approval) or Autonomous (auto-tier actions run on
  their own). Any environment may be Shadow or Supervised. Autonomous needs fixes going to the product.
- **Where approved fixes go.** To a mock, as every new environment starts, or to the product. Fixes go to the product only once
  the saved map has an Action endpoint marked "The product", and never from a Safe Mode environment. Sending them back to the
  mock takes an Autonomous environment back to Supervised.

The executor enforces the second at every call: while fixes go to the mock, it calls the map's Action endpoint only if the
map marks it "A mock of the product"; one marked as the product, or not marked, is refused before any call
(`endpoint_not_a_mock`). So an Admin who points a mock environment's map at the real product gets a refusal, not a change.

**Read-only checks of databases and Kafka (story M-10).** A Database box with a read-only user is signed in to, not just
reached: PostgreSQL (asyncpg, in a read-only session) and Oracle (python-oracledb in thin mode, no Oracle client in the image),
asking the server's version. SQL Server, Fabric and MySQL are still checked by their port until their drivers are added. A Kafka
box with a consumer group has its lag read (committed offsets against the partitions' ends); over its `max_lag`, the check and
the probe fail, which opens an incident on the box. Plaintext, SASL_SSL PLAIN and SCRAM-SHA-512 are supported.

**Actions name their boxes (story M-09).** Each action in a pack says which kinds of box it changes (`affects`: frontend,
backend, app, database, bus, sftp, saas). An approval lists, per step, the boxes on the environment's map it touches: the
incident's own box when it is of that kind, else every box that is; an Application service counts as what it covers. Actions
still go only to the environment's Action endpoint.

**Owners and unplaced logs (story M-08).** Each monitored box has an owner and a contact, and the Aegis box the environment's
default owner; they replace the pack's `owners.yaml`. An incident no known fault explains goes to the owner of its box (by log
name, probe or rule), else the default. The live map lists the log names seen in the last day that no box lists.

**Any shape of application (story M-07).** An Admin draws the application as it is built: separate Frontend, Backend and
Database boxes, one Application service, an Application service plus a Database, or any mix. Nothing requires a shape. Each box is
watched by what it has: its log names (lines, silence, new errors), its rules (incidents), and its address, which the signals
service probes every `probe_seconds` with the same request as Test connection. `PROBE_FAILURES_BEFORE_INCIDENT` failures in a
row (default 1: the first failed probe) raise an `unreachable` candidate, which opens U01 at HIGH on that box (its evidence
names it `map/<id>`), titled "<Name> is down" and kept Open while the box is down, even when no automatic action applies. When
the box answers again its incident closes by itself ("<Name> answers again (down for 4m 12s)", recovered on its own); one a
person already closed is left alone, and a later outage is a new incident. A box is Down
while its probe gets no answer, Connected while it answers or logs, and Not monitored with neither; a test passed when the map
was saved is not a live signal.

### 2. One map per environment (decided)

Each environment of a product has its own map: its own systems, links and settings. An environment's map starts empty, apart from
Aegis itself. "Copy from another environment" (systems and links, without secrets) saves redrawing the same architecture; it's
optional.

**What Aegis needs to work** (the readiness checklist shown beside the map):

| Need | Without it |
|---|---|
| A log source | Nothing is detected in this environment |
| An AI model provider | Detection uses its fallback rules, and solutions are the catalog's text only |
| A knowledge base | Solutions have no citations or similar incidents |
| An action endpoint | Fixes can be proposed and approved but not run |
| Notifications | Optional: nobody is told outside the console |

### 3. Draft, test connection, then save (decided)

Changing a live integration changes what Aegis reads and where it sends actions. So edits aren't live as they happen:
- An Admin's changes go into the environment's **draft**: positions, systems, links, settings.
- Every system with a connection that's new or changed must pass **Test connection** in the draft. Save stays disabled until it
  has, and a later edit to that system invalidates the test.
- **Save** makes the draft live, as a new version. It needs the Admin role, a sign-in from the last 15 minutes and a reason, and
  it's written to the audit ledger. **Roll back** re-saves an earlier version the same way. There is no second Admin.
- Within a few seconds the signals service, executor, model gateway and kb client pick up the saved version (section 5).
- Everyone else sees the saved map with live statuses. Only Admins see the draft and the editor.

### 4. Secrets

- Encrypted in Postgres with the key from `INTEGRATION_KEYS_FILE` (Fernet, AES-128 with HMAC).
- Write-only: the API never returns them. The console shows "set, ends …a1f3" and offers Replace or Clear.
- Never written to logs, the audit ledger, a model prompt or an error message. The audit records "token replaced", not the token.
- Rotation: replace the secret in a draft and publish. The old value isn't kept.

### 5. How the rest of Aegis reads it

| Reader | Today | After |
|---|---|---|
| Signals service | `SourceSettings` from `.env`, read at start | **Done (M-04).** `SourceSettings` from the saved maps: each environment's Loki (one per map). It reads the maps every `SIGNALS_SOURCES_REFRESH_SECONDS` (10 s), starts, restarts or stops readers, and keeps each source's cursor. A new product, or a change of the environment replays borrow, rebuilds the pipeline in place; the service also makes each product's Kafka topics. Environments are added by an Admin (`POST /products/{product}/environments`), not listed in `.env` |
| Executor (worker) | Action endpoint per environment from settings | **Done (M-06).** The environment's Action endpoint on its saved map, read at every call: its URL, timeout, and its own authentication on top of the signed token (an API key header, or mutual TLS). The signing key stays in `.env` |
| Model gateway | One model from `LLM_*` | **Done (M-05), not on the map.** An Admin sets up models under Agents → AI models (open-source servers: vLLM, Ollama, Hugging Face TGI, LM Studio / llama.cpp; OpenAI-compatible; Azure OpenAI), each tested before it is saved, and picks each model-calling agent's model from a dropdown (Detection and Solution today). Read again every 10 s; an agent with none falls back |
| Knowledge client | `KB_*` | Stays in `.env` (decided 18 Oct): kb-api is Aegis's own service, sharing its token secret with the backend. The map shows it as a fixed box |
| Map status (C6) | n/a | Each system's status comes from what its capabilities give: logs, incidents for its rules, its probe, the source state, heartbeats |

The `SETTINGS_SOURCE` switch that G17 reserved becomes the only implementation, `database`. The `.env` implementation is removed, so
there is no fallback.

### 6. Moving off `.env` (decided: start empty)

There's no import. The third-party keys (`<PRODUCT>_<ENV>_LOKI_*`, `LLM_*` and the rest) are removed from `.env.example`, and the
backend refuses to start if they're still set, so nobody keeps editing the wrong place. Each environment starts with an empty map
showing only Aegis, and the readiness checklist says what's missing.

### 7. Safety checks on what an Admin can enter

- **Addresses:** `https` only, except for hosts on an allow-list in `.env` (for the local stack). No link-local or metadata
  addresses (169.254.x), so the map can't be used to make Aegis call an internal service it shouldn't (SSRF).
- **Test connection** runs on the server with a short timeout and a fixed request: for Loki, its label list (which logs in with the
  credentials given, so wrong ones fail on Loki's 401/403) and the newest line the selector matches in the last 24 hours (none is a
  failure, since Loki answers a typo with the same empty 200; only the line's labels are shown, never the line; `/ready` is never
  called, as gateways often don't serve it), a model's
  fixed prompt with no data, an endpoint's health. It shows the result and the time taken. It never sends logs or incident data.
- **Outside the network:** an AI provider marked as outside the network needs an extra acknowledgement before any job can use it.
- **Can't publish a broken map:** publishing is refused when an environment has no log source, or when a system's required
  settings are missing.

### 8. The editor in the console

- **Canvas:** React Flow (`@xyflow/react`, MIT, widely used). It gives drag and drop, ports to connect, zoom, a minimap and
  keyboard support. The read-only map uses the same component, so editor and live view look the same.
- **Palette** on the left: the component types. Drag one in, and it's placed and named.
- **Connect** by dragging from one system's edge to another's, then naming the link ("Publishes extract events").
- **Inspector** on the right, for the selected system: name, role, a tab per environment for its settings, log component names,
  rules (picked from the product's catalog), Test connection, and Remove.
- **Bar** across the top while editing: "Draft · 4 changes · Discard · Review and publish".
- **Live view:** statuses, the needs-attention list and incidents per system, as in the prototype.

### 9. Data model (for review, not final)

| Table | Holds |
|---|---|
| `map_versions` | product, version number, state (draft or published), published_by and at, reason |
| `map_nodes` | version, node id, type, name, role, x, y, log component names, rule codes |
| `map_links` | version, from node, to node, label |
| `node_settings` | version, node, environment, non-secret values (JSONB, validated against the type), "not in this environment" flag |
| `node_secrets` | version, node, environment, field, encrypted value, last four characters, set_by, set_at |

Each publish copies the draft into a new published version. Rows are never edited after publishing, so a rollback just
re-publishes an older version.

## What this changes in the plan

| Was | Becomes |
|---|---|
| C-05 System Map from `topology.yaml` | **M-01** map data model, versions, secrets; **M-02** map API (read live, edit draft, publish, roll back, test connection); **M-03** status per system from capabilities (the rules written for C-05 are kept) |
| G17 `.env` settings | **M-04 (done)** signals service reads Loki sources from the saved map, with live reload; **M-05** executor, kb client and gateway read theirs; **M-06** `import-env` and removing the old keys |
| C-06 AI Models, keys in `ai_providers` | **M-05:** `ai_models` (keys encrypted), set up under Agents, one per agent that calls a model; not on the map |
| Web console | The map editor (React Flow), after the read-only map |

C-01 to C-04 (done) are unaffected. C-07 (commentary), C-08 (reports), C-09 (Ask Aegis) and C-10 (demo scenarios) follow as
planned, reading the model and kb through the map.

## Next

Prototype the editor in `aegisrite-web/prototype/aegis-console-prototype.html` (palette, drag and drop, connect, inspector, Test
connection, Save) and get approval. Then build M-01 to M-06.
