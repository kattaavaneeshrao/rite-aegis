# Running Aegis on an external PostgreSQL

By default Aegis keeps all its data in the `aegis-database` container (PostgreSQL 16 with pgvector) on the same
machine. This guide moves it to a PostgreSQL server somebody else runs, and keeps the container as the way back.
Nothing changes for an installation that does not opt in: the container, its volume, `make up` and
`scripts/update-from-images.sh` behave as before.

**The external database is for the server only.** Local development (a developer's machine, `make up` from a
checkout) keeps the built-in database: leave `POSTGRES_HOST=database` and `COMPOSE_PROFILES=internal-db,qdrant`, and
nothing here applies. The Aegis server has already been migrated to the external PostgreSQL with the scripts described
below; this guide records the layout they produce, so that it can be repeated, checked or rebuilt.

Every host, user and password below is a placeholder (`db.example.internal`, `ADMIN_PW`, ...). Put real ones only in
the server's `.env`, never in a file under git, a commit message or a ticket.

## 1. How the two modes are chosen

| | Built-in (default) | External |
|---|---|---|
| `POSTGRES_HOST` | `database` | the server's name or address |
| `POSTGRES_PORT` | `5432` | the server's port |
| `POSTGRES_SSLMODE` | `disable` | `require` or `verify-full` (see 5) |
| `COMPOSE_PROFILES` | `internal-db,qdrant` | empty, or only profiles you want (`sdlc`, `tools`) |
| the `database` container | runs | is not created |

- The `database` service is in the compose profile `internal-db`; Qdrant is in the profile `qdrant`. Services that
  waited for them (`depends_on: ... required: false`) simply start without them. **Docker Compose 2.20 or newer is
  needed** (`docker compose version`).
- `make` (and `scripts/update-from-images.sh`) add `--profile internal-db` by themselves whenever `POSTGRES_HOST` in
  `.env` is `database`, and `--profile qdrant` unless `KB_VECTOR_BACKEND` is `pgvector`. So an `.env` from before this
  change keeps working without a `COMPOSE_PROFILES` line. With an external host, `make up` refuses to run if
  `COMPOSE_PROFILES` still lists `internal-db`.
- `make down`, `make up`, `make ps` and `make db-init` use the same rule. Plain `docker compose` commands need
  `COMPOSE_PROFILES` in `.env` (it is read from there) or `--profile` flags.

### Settings (all in `.env`, documented in `.env.example`)

| Setting | Meaning |
|---|---|
| `POSTGRES_SSLMODE` | `disable` (default), `require` (encrypted, certificate not checked) or `verify-full` (certificate must chain to the CA and name `POSTGRES_HOST`). One setting, applied to the backend, worker, signals, Celery, Alembic, the knowledge base (runtime and migrations), Core (Temporal), the SDLC service and the init jobs. |
| `POSTGRES_SSLROOTCERT` | For `verify-full`: save the CA certificate as `.secrets/db/ca.pem` and set this to `/run/secrets/db/ca.pem` (the same path in every container). |
| `POSTGRES_SCHEMA` | Empty (default): Aegis's tables are in the database's default schema (`public`). Set (lower-case letters, digits, `_`; e.g. `aegis_dev`): every backend connection uses that schema alone as its `search_path`, and the migrations create it if it is missing, so several environments can share one database (`aegis_dev`, `aegis_sit`). The login needs `CREATE` on the database to make the schema, or the DBA makes it and grants `USAGE, CREATE` on it. |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` | Aegis's own role (`aegis`): owns the tables of the `aegis` database and (by default) of the knowledge base's, and runs the migrations. |
| `CORE_DB_USER` / `CORE_DB_PASSWORD` | Core's (Temporal's) role (`temporal`), owner of the tables in its two databases. Default: the same as `POSTGRES_USER`. |
| `CORE_SKIP_DB_CREATE` | `true` once `make db-init` has made Core's databases (Core then only creates their tables). |
| `KB_DB_USER` (default `aegis_kb`) / `KB_DB_PASSWORD` | The knowledge base's runtime role. |
| `KB_MIGRATION_DB_USER` / `_PASSWORD` | Who runs the knowledge base's migrations and owns its tables. Default: `POSTGRES_USER` (as on the server). May be `aegis_kb` itself, or the one login of a shared database: the row-level-security policies are `FORCE`d (kb migration 0002), so they bind the owner too. Separate roles remain the stronger setup: the owner can switch the policies off. |
| `SDLC_DB_USER` (default `aegis_sdlc`) / `SDLC_DB_PASSWORD` | The SDLC service's role; owns its tables. |
| `DB_ADMIN_USER` / `DB_ADMIN_PASSWORD` | The DBA's login: used only by `make db-init` and `restore-external.sh`. Empty: single-login mode (see 2). |
| `KB_DB_SCHEMA` | Empty (default): the knowledge base's tables in schema `ai` and its pgvector tables in `public`. Set (e.g. `aegis_dev_kb`): both go into that schema, so environments can share one database. |
| `KB_VECTOR_BACKEND` | `qdrant` (default) or `pgvector` (vectors in the knowledge base's PostgreSQL database; see 6). |

Passwords in the URLs that Compose builds for the knowledge base and the SDLC service are not percent-encoded: use
letters and digits (the backend's own URL is encoded for you).

## 2. Roles: separate (recommended) or one login

**Separate roles (the default for external mode).** The DBA's login is only the admin; each part of Aegis has its own
role and its own password in `.env`:

**Every Aegis database is owned by the admin login** (`postgres`, like the server's other databases). The app logins
do not own databases; they get rights on them, and create and own the **tables**:

| Login | Rights on databases | Owns (tables) | Used by |
|---|---|---|---|
| `aegis` (`POSTGRES_USER`) | `CONNECT, CREATE, TEMPORARY` on `aegis` and `aegis_kb`; `USAGE, CREATE` on schema `public` in both | the main tables and the knowledge base's tables (`aegis_kb`, unless `KB_MIGRATION_DB_USER` says otherwise) | backend, worker, signals, Celery, Alembic, kb migrations |
| `temporal` (`CORE_DB_USER`) | the same on `temporal` and `temporal_visibility` | both Temporal databases' tables | Core |
| `aegis_kb` (`KB_DB_USER`) | `CONNECT, TEMPORARY` on `aegis_kb`; `USAGE, CREATE` on its schema `public` (the pgvector tables) | nothing, so row-level security binds it | kb-api, kb-worker |
| `aegis_sdlc` (`SDLC_DB_USER`) | the same as `aegis`, on `aegis_sdlc` | the SDLC service's tables | the SDLC service |

None is a superuser, may create databases or roles. `make db-init` (`docker/db/init-external.sh`, safe to re-run)
makes the roles, the five databases (`aegis`, `aegis_kb`, `aegis_sdlc`, `temporal`, `temporal_visibility`, owned by the
admin; one that exists under another owner is handed to the admin), grants the rights above, takes `CONNECT` away from
`PUBLIC`, creates `btree_gin` in `temporal_visibility` and (with `KB_VECTOR_BACKEND=pgvector`) the `vector` extension.
The restore then runs as the admin with `pg_restore --no-owner --role=<login>`, which is how the app logins come to
own their tables.

**One login (fallback).** Leave `DB_ADMIN_*` and `CORE_DB_*` unset and set `POSTGRES_USER`, `KB_DB_USER` and
`SDLC_DB_USER` to that one login (and the three passwords to its password). `make db-init` then creates no role and the
databases belong to the login. Simpler, but every service holds a login that can do anything on the server, and a
leak of any one container's `.env` is a leak of all of it. Prefer separate roles.

Things that need the admin even with separate roles: creating extensions, creating databases, and the map's monitoring
login (below). `pg_restore --role=<login>` needs the admin to be a superuser or a member of the app logins.

**Aegis's own database health** is read by the backend over its own connection (`GET /api/v1/platform/database`), so no monitoring login or extra role is needed.

## 3. Server facts and prerequisites

- PostgreSQL 16 or newer. The current data is PostgreSQL 16; the target in use is PostgreSQL 18. Restoring a 16 dump
  into 18 works (tested). The restore and verify scripts use the `postgres:18` client image (`PG_IMAGE=` to change):
  `pg_restore` must be at least the server's version.
- Core (`temporalio/auto-setup:1.29.7`) was tested running on PostgreSQL 18.2 with a restored copy of its databases.
  A first-time Temporal schema setup on PostgreSQL 18 was **not** tested here; Temporal's own documentation is the
  authority on which PostgreSQL versions each release supports. If Core refuses to start on a new schema, check its log.
- pgvector 0.8 or newer is needed only when `KB_VECTOR_BACKEND=pgvector`, and the DBA installs it (the
  `pgvector/pgvector` image, or the `postgresql-NN-pgvector` package). It may be installed later: until then
  `make db-init` stops with "could not create the vector extension ... pgvector 0.8 or newer must be installed on the
  server", and the knowledge base on pgvector fails with that same kind of message (pgvector.py names the missing
  extension). Run `make db-init` again once it is there.
- The server is reachable on a non-default port; set `POSTGRES_PORT`. If it has no TLS yet, `POSTGRES_SSLMODE=disable`
  works, but see 7.
- No other Aegis container needs the server; the Aegis machine needs outbound access to its host and port.

## 4. Runbook

Take your time over (a) to (c): they do not touch the live application. (d) is the only step with downtime.

### (a) A test copy while the live application runs

On the Aegis server, in the repository root:

```bash
scripts/db/dump-builtin.sh ./db-dump-test
```

It dumps every database of `aegis-database` (globals without passwords, one `pg_dump -Fc` per database, exact row
counts of every table, `info.txt` with versions, sizes and extensions) without stopping anything. Read
`db-dump-test/info.txt`.

### (b) Restore it into the external server

1. Put the external settings in `.env` for the test (or a copy of it, see (c)): `POSTGRES_HOST`, `POSTGRES_PORT`,
   `POSTGRES_SSLMODE`, the role names and passwords, `DB_ADMIN_USER`, `KB_VECTOR_BACKEND`, and drop `internal-db`
   from `COMPOSE_PROFILES`. Give the admin password for one command instead of storing it:

   ```bash
   DB_ADMIN_PASSWORD='ADMIN_PW' make db-init          # roles, databases, extensions; safe to re-run
   ```

2. Restore. Credentials come from the environment, or are asked for; never as arguments:

   ```bash
   export PGHOST=db.example.internal PGPORT=5432 PGUSER=ADMIN_USER PGSSLMODE=require
   export PGPASSWORD='ADMIN_PW' KB_DB_PASSWORD='...'      # as in .env
   scripts/db/restore-external.sh ./db-dump-test
   scripts/db/verify.sh ./db-dump-test
   ```

   Each database is restored with `--no-owner --role=<login>`, so `aegis`, `temporal` and the others own the tables they
   get back and the admin owns none. Extensions are created by the admin and their `EXTENSION` entries are skipped in the
   restore. The script ends by
   comparing row counts with the source. A copy taken while Aegis ran may differ in busy tables (signal lines, audit,
   Temporal history); the cutover copy, taken with the application stopped, must match exactly. Running it again
   replaces the data again (`--clean`).

### (c) Run a TEST Aegis against the copy

The test instance must not behave like a second live Aegis. Everything that acts on the outside lives in the
**services**, so the test instance runs only the API and what it needs:

- **Do not start** `worker` (incident workflows, approvals, the executor and the allow-listed actions, the Oversight
  schedules and its 7-day watch, which run as Temporal workflows restored with the copy), `signals` (reads each
  environment's Loki, runs the component probes and the detection agents' inputs), `celery-worker` and `celery-beat`
  (the Teams and Email notification poller every 15 s, the retention purge at 01:30 UTC). Start `backend`, `web`, and
  their dependencies:

  ```bash
  docker compose -p aegis-test --env-file .env -f docker/docker-compose.test.yml up -d --wait backend web
  ```

- Where the settings are: Teams and Email boxes, the Loki box and its probe interval, the action endpoints and the
  allow-list of hosts (`INTEGRATION_HTTP_ALLOWED_HOSTS`, Governance, Plain-http hosts) are saved **in the database**
  on each environment's System Map, so the copy carries them. Their secrets (Teams webhook, SMTP password, tokens) are
  encrypted with `.secrets/integrations.key`: do not copy that key to the test instance, let `make keys` make a new
  one, and the copied secrets cannot be opened. `CONSOLE_BASE_URL` (links in notifications) and the
  `NOTIFY_*` switches are `.env` settings: set `CONSOLE_BASE_URL=` empty and the `NOTIFY_*` to `false`. The Detect
  agent's mode (off, shadow, live) is per environment, set by an Admin on the agent's card: set it to off.
  `EVENT_CONSUMER_ENABLED=false` stops the worker consuming detections should one ever be started.
- Belt and braces, once the test backend is up: `make killswitch ON=true REASON="test copy"` (a record in the test
  copy only), which stops every action.
- The test instance needs its own container names and ports, because the live stack's names (`aegis-backend`, ...)
  are fixed. Make a test compose file and give the test `.env` other host ports (`BACKEND_PORT`, `FRONTEND_PORT`,
  `OPA_PORT`, `CORE_GRPC_PORT`, `KB_HOST_PORT`, `REDIS_HOST_PORT`, `KAFKA_PORT`, ...), or run the test on another machine:

  ```bash
  sed '/^    container_name:/d; s/^name: aegis$/name: aegis-test/' docker/docker-compose.yml > docker/docker-compose.test.yml
  ```

- **v2's Alembic upgrades the copy's schema on first start, and that is one way.** The backend runs
  `alembic upgrade head` when it starts; there is no downgrade. That is fine on a copy; it is why you never point a
  newer version at the built-in database you may need to fall back to.
- Smoke check: `curl http://localhost:<BACKEND_PORT>/health`, `docker compose -p aegis-test ... exec -T backend alembic
  current` (shows the head), sign in to the console, open an incident and the System Map, and (knowledge base)
  `scripts/smoke.py` (it checks a running knowledge base through its API; see its header for the command).

Throw the test instance away with `docker compose -p aegis-test ... down -v` and, if you like, drop and re-create the
copy before the real cutover (`restore-external.sh` does `--clean`).

### (d) Cutover

Plan a short window. Rollback stays possible until you delete the old container and its volume.

1. Announce it. Stop the **application** so nothing writes, but leave `aegis-database` running (and `aegis-qdrant`
   if the knowledge base is moving to pgvector, see 6):

   ```bash
   docker stop aegis-web aegis-backend aegis-worker aegis-signals aegis-celery-worker aegis-celery-beat aegis-kb-api aegis-kb-worker aegis-core
   ```

2. Final dump, restore with `--clean`, and check the counts match exactly:

   ```bash
   scripts/db/dump-builtin.sh ./db-dump-final
   scripts/db/restore-external.sh ./db-dump-final
   scripts/db/verify.sh ./db-dump-final          # every table must say OK
   ```

3. Back up the old `.env` (`cp .env .env.builtin`), then edit `.env`: `POSTGRES_HOST`, `POSTGRES_PORT`,
   `POSTGRES_SSLMODE`, the role settings of 1 and 2, `COMPOSE_PROFILES` without `internal-db` (and without `qdrant` if
   moving to pgvector). `docker compose --env-file .env -f docker/docker-compose.yml config > /dev/null` must succeed.
4. Start the new version: `scripts/update-from-images.sh <tag>` (with `ACK_EXTERNAL_DB_BACKUP=1` after you have
   the backup of the external server that 2 gave you) or `make up`. The backend applies migrations to the restored
   copy, once.
5. If the vectors move to pgvector, do 6 now.
6. Smoke check as in (c), and watch the first incident or probe come through; then remove the kill switch if you set it.

**Rollback.** Stop the new stack (`make down`), put the old `.env` back (`cp .env.builtin .env`), and start the old
version against the built-in container, which was never touched: `make up` (POSTGRES_HOST=database brings
`aegis-database` back with its volume). Anything written to the external server after the cutover is not in the built-in
database. Do not delete the old volume (`aegis_database_data`) until you are sure; the external copy and the built-in
one then diverge, so decide which is the truth rather than switching back and forth.

## 5. Security

- **Use TLS.** The server currently has none: with `POSTGRES_SSLMODE=disable` the passwords and every row cross the
  internet in clear. Ask the DBA to enable TLS (`ssl = on` and a certificate), then use `require`, or better
  `verify-full` with the server's CA certificate in `.secrets/db/ca.pem` (the certificate must name `POSTGRES_HOST`).
  With `require` the traffic is encrypted but the server's identity is not checked.
- **Restrict the port** (`pg_hba.conf` or a firewall) to the Aegis server's address only.
- **Rotate the shared password** that was used while the server was set up and any password that appeared in a chat or
  ticket; the application roles get their own passwords from `.env` (letters and digits, 24 or more of them).
- Keep the admin password out of `.env` once `make db-init` and the restore are done: pass it for the one command.
- **Delete the dump directories** (`db-dump-test`, `db-dump-final`) and the `backups/` of the update script when you are
  finished: they hold all of Aegis's data unencrypted. They are created with mode 700.

## 6. The knowledge base on pgvector

With `KB_VECTOR_BACKEND=pgvector` the vectors are in the `aegis_kb` database (tables `kb_chunks__<generation>`,
managed by the knowledge base itself: no migration creates them) and neither Qdrant nor its volume is needed
(`qdrant` is a profile; leave it out). The extension is made by `make db-init`, and `aegis_kb`'s right to create the vector tables
(`USAGE, CREATE` on schema `public`) is part of the standard layout in 2. The database is owned by the admin, its
metadata tables by `aegis`, and the pgvector tables by `aegis_kb`, so row-level security binds `aegis_kb`.

The chunk text and vectors of the existing index live in **Qdrant**, not in PostgreSQL: the restored `aegis_kb`
database holds only metadata (sources, documents, sync runs, the embedding cache). So the vectors move with the
existing command `aegis-kb copy-store --from qdrant`, which reads every chunk from the old store (text, access list,
sensitivity), embeds it through the embedding cache (the cache came with the restore, so text already embedded costs
no model call), writes it to pgvector and verifies the copy chunk by chunk. It needs the old Qdrant reachable and
writes stopped. At cutover step 6 (the old Qdrant is still running from the old stack, published on `localhost:6333`):

```bash
# once: create the pgvector tables
docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps kb-api ensure-store
# copy the index, reading the old Qdrant through the host
docker compose --env-file .env -f docker/docker-compose.yml run --rm --no-deps \
  -e AEGIS_KB_QDRANT_URL=http://host.docker.internal:6333 kb-api copy-store --from qdrant
```

It stops with a message if the target is not empty or if the source changed meanwhile; run it again. Then check:

```bash
# vectors = what the metadata database believes is indexed
psql ... -d aegis_kb -Atc "select count(*) from kb_chunks__<generation>"          # <generation> is printed by ensure-store
psql ... -d aegis_kb -Atc "select coalesce(sum(chunk_count), 0) from ai.kb_document"
# and a real search
docker compose --env-file .env -f docker/docker-compose.yml exec kb-api aegis-kb search "a question your runbooks answer" --product-id <product uuid>
```

(any `psql`; or `docker run --rm -it postgres:18 psql "host=... dbname=aegis_kb user=<admin> sslmode=require"`). Run the
`kb_document` count as the DBA's admin login: row-level security shows the app logins, the owner included, no rows
without a product scope. With `KB_DB_SCHEMA` set, read `<schema>.kb_document` instead of `ai.kb_document`.
No Qdrant to copy from (it was lost, or you want a clean index)? Then the index is rebuilt from where it came from,
which is slower, needs the embedding server, and was **not** run here:

1. the packs' runbooks and catalog: `make kb-load PRODUCT=<KEY>` (it runs `aegis-kb load-pack /packs/<pack>
   --product-id <uuid>`; add `--force` to re-index documents the metadata already lists as indexed, which a plain
   run skips);
2. the fixes written from incident history (kind `fix`): `kb_backfill_markers` in the `aegis` database remembers each
   incident already written, so the backfill skips them all. Empty it first (`TRUNCATE kb_backfill_markers;` as the
   `aegis` role), then `docker compose ... exec -T backend python -m app.cli backfill-kb --limit 500 --reason "pgvector
   rebuild"` until it reports nothing left (try `--dry-run` first). Whether the knowledge base accepts a `fix` it
   already lists as a document is for that run to show.

Prefer `copy-store`: it keeps exactly what the old index held.
Not run here: `copy-store` against a real Qdrant (its logic is covered by `services/kb/tests/unit/test_copy_store.py`);
what was run: the knowledge base on pgvector 0.8.1 on PostgreSQL 18, creating its tables as `aegis_kb`, indexing the
RiteSync pack (78 chunks, 78 vectors, with a stand-in embedder) and searching.

## 7. The SDLC service on the same server

In this repository the `sdlc` profile follows the same settings: `sdlc-db-init` (a check, or the creation with a
privileged login), `sdlc-migrate` and the SDLC containers build `SDLC_DATABASE_URL` from `SDLC_DB_USER`,
`SDLC_DB_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT`, `SDLC_DB_NAME` and `POSTGRES_SSLMODE` (appended as `?ssl=<mode>`,
and `PGSSLROOTCERT` for `verify-full`). `make db-init` creates the role and database when `SDLC_DB_PASSWORD` is set.

A **standalone** SDLC-Service deployment (its own compose, not this one) needs only:

| It must set | To |
|---|---|
| `SDLC_DATABASE_URL` | `postgresql+asyncpg://aegis_sdlc:<password>@db.example.internal:<port>/aegis_sdlc?ssl=require` (the password percent-encoded; its settings validator accepts only `postgresql+asyncpg://`) |
| for `verify-full` | the same with `?ssl=verify-full`, and the environment variable `PGSSLROOTCERT` pointing at the CA file inside the container |
| role and database | made by `make db-init` here, or by the DBA (database owned by the admin; `aegis_sdlc` with `CONNECT, CREATE, TEMPORARY` on it and `USAGE, CREATE` on schema `public`) |

SDLC-Service has no separate sslmode setting: TLS is whatever the URL's `ssl=` query says, which SQLAlchemy hands to
asyncpg for the application and for Alembic (`SDLC_DATABASE_URL` is read by both). It builds its engine with
`connect_args` limited to `application_name`, so the CA file must come through `PGSSLROOTCERT`, not a setting. Nothing in
that repository has to change for `require`.

## 8. What was verified

Against throwaway containers (a PostgreSQL 18.2 with pgvector 0.8.1 and TLS standing in for the external server, a
separate compose project and ports):

- the built-in mode: the stack comes up healthy, Alembic at head, kb migrated;
- `make db-init` on an empty server (separate roles) and on one that already has everything (a re-run), and in
  single-login mode; `dump-builtin.sh` from the running container; `restore-external.sh` and `verify.sh` from a 16
  dump into 18 with every table's row count equal; table ownership by the application roles and database ownership by the admin;
- external mode over TLS (`require`): backend and Core healthy on the restored copy, the backend connecting as `aegis`
  over TLS, Core as `temporal` over TLS, the knowledge base on pgvector.

`verify-full` was exercised from the backend's own code against that server with its certificate as the CA: a host
that the certificate does not name (an address instead of its name) was refused, `require` connected. Not run:
`verify-full` end to end through the containers (the certificate paths are wired: asyncpg uses `PGSSLROOTCERT`, Core gets
`SQL_CA`/`POSTGRES_TLS_CA_FILE`, the backend an SSL context from `POSTGRES_SSLROOTCERT`), the `sdlc` profile with a real
SDLC image, a first-time Core schema on PostgreSQL 18, `copy-store` from a real Qdrant, `update-from-images.sh`
against a registry.
