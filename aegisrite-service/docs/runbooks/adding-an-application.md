# Runbook: adding an application to monitor

Aegis monitors several applications' logs, not only RiteSync's (decision G37). Each application is a
**product**, with its own:
- registry entry and environments;
- System Map per environment, which says where its logs are read from (its Loki);
- pack: rules, actions, log mapping, vocabulary, evaluation sets;
- Kafka topics and Core task queues;
- knowledge scope and agent controls.

Nothing in the code is RiteSync's alone. RiteSync's pack (`backend/packs/ritesync/`, `packs/ritesync/`) is the
worked example to copy. Below, `OTHERAPP` stands for the new application's key: capitals, digits and `_`,
starting with a letter. Its pack directories are the key in lower case (`otherapp`).

Nothing is set up in advance, RiteSync included: an Admin registers each application and creates its environments.
Nothing loads by itself: an Admin imports the application's pack file in the console's Catalog, or writes its rules
and actions there. After that the database holds them, and the Catalog is where they change. The worker restarts
itself within half a minute of a registration to poll the new application's queues.

## 1. Register it

An Admin does it in the console: **Applications & Environments → Monitor another application**, with the key, the
name and a reason (`POST /api/v1/products`). Or, with the stack up:

```bash
make register-product PRODUCT=OTHERAPP NAME="Other App" BY=you@rite.digital
```

Either way, this creates:
- **the product,** with no environments: an Admin adds them next (section 3);
- **the Planning agent's control for it,** with an **empty action allow-list**. Nothing is proposed to run for
  the new application until an Admin allows its actions in Governance;
- **the platform's rules U01 and U02,** which the rule-free checks raise.

It writes a PRODUCT_REGISTERED audit block, with the console's reason. Running the command again changes
nothing; the console says the application is already registered.

## 2. Write its pack

| File | What it holds | Copy from |
|---|---|---|
| `backend/packs/otherapp/pack.yaml` | `product: OTHERAPP` and a version; bump the version on every rule or action change | `backend/packs/ritesync/pack.yaml` |
| `backend/packs/otherapp/actions.yaml` | the actions Aegis may propose: parameters, preview, precondition, verification, rollback, and which kinds of box on the System Map each changes (`affects`) | `backend/packs/ritesync/actions.yaml` |
| `backend/packs/otherapp/signals.yaml` | how its log lines map to Aegis's signal fields (level, component, entity, request id, HTTP status, event, error code); in the file as `log_mapping`, changed later under **Catalog → Log mapping**. With a status source, 5xx lines are errors and other 4xx warnings; `error_statuses` (e.g. `[5xx, 401, 429]` or `[5xx, 4xx]`) lists what counts as an error | `backend/packs/ritesync/signals.yaml` |
| `backend/packs/otherapp/freshness.yaml` | optional: the tables it loads on a schedule, for missed-load alerts; changed later under **Catalog → Freshness** | `backend/packs/ritesync/freshness.yaml` |
| `packs/otherapp/pack.yaml` | its knowledge sources, vocabulary and golden questions | `packs/ritesync/pack.yaml` |
| `packs/otherapp/knowledge/catalog/faults/*.json` | its faults. A fault with a `detection` block is a rule; its `action` or `action_plan` is its fix | `packs/ritesync/knowledge/catalog/faults/` |
| `packs/otherapp/knowledge/runbooks/` | its runbooks, as Markdown | `packs/ritesync/knowledge/runbooks/` |
| `packs/otherapp/vocabulary.yaml` | its abbreviations and synonyms for search; they apply to this application only | `packs/ritesync/vocabulary.yaml` |
| `packs/otherapp/eval/detection.jsonl` | labelled cases for the detection evaluation | `packs/ritesync/eval/detection.jsonl` |

Then write its importable file and import it:

```bash
make export-pack PRODUCT=OTHERAPP      # writes backend/packs/otherapp/OTHERAPP.aegis-pack.json from the files above
```

In the console, **Catalog → Import a pack file**: choose the file, check what it would add and change, and import it
with a reason (`POST /api/v1/products/OTHERAPP/pack:import`, audited as PACK_IMPORTED). Or, with the stack up,
`make import-pack PRODUCT=OTHERAPP REASON="..."`. The file is checked first: unknown actions, placeholders or preview
names are refused, with the item named. An import adds and updates by code and disables nothing. Rules and actions can
also be added and changed one at a time in the Catalog.

## 3. Its environments and their System Maps

Nothing about where its logs live goes in `.env` (story M-04). As an Admin:

1. **Add each environment:** in the console, or `POST /api/v1/products/OTHERAPP/environments` with
   `{"key": "DEV", "reason": "..."}`, or `python -m app.cli add-environment --product OTHERAPP --environment DEV
   --reason "..."`. It starts Supervised (every fix needs a person's approval), with an empty map.
2. **Add its Loki to the environment's map:** the base URL, the stream selector (`{job="<its job>"}`),
   authentication and its token or password, how often to read it, and its Grafana link. Test the connection, then
   save the map. The signals service starts reading it within `SIGNALS_SOURCES_REFRESH_SECONDS`, with no restart.
3. **Add its Action endpoint to the map**, where Aegis sends approved fixes: the base URL and, if a gateway sits in
   front of the application, its API key header or client certificate. Without one, fixes can be approved but not
   run, and the environment can't be made Autonomous.
4. **Draw the application and say who owns what:** add its parts as Frontend, Backend, Application service, Database
   and the rest, in whatever shape it has, with each one's log names and rules. Set an owner and contact on each box,
   and a default owner on the Aegis box: an incident no known fault explains goes to its box's owner, else the
   default. Log names Aegis sees that no box lists are shown on the map, so nothing is left unplaced.

### Database monitoring: the read-only user

A Database box with a **read-only user and password** (and an engine Aegis can sign in to) is timed on every probe:
how long signing in takes, how long a `SELECT 1` takes, and how many connections are in use against the server's
limit. The System Health page shows each database against its usual response (the median of the last 7 days, known
after 20 samples), and Aegis opens an incident when a database answers `DB_SLOW_FACTOR` times slower than usual (and
`DB_SLOW_MIN_EXTRA_MS` ms more) for `DB_SLOW_PROBES` probes in a row, or has `DB_POOL_WARN_PCT` percent or more of its
connections in use for 2 probes in a row. It reads only the system views below, never a table of the application.
PostgreSQL, Oracle, MySQL/MariaDB and SQL Server are timed; **Fabric** (and a box without a user) is checked by its
port only. If a user lacks the privilege to count sessions, the database is still timed and shows no connection count
(never a wrong one): its box says "Connection use can't be read" and what to grant, and so does the box's Test
button, which also reads "connections 46 of 100" when it can. Create the user as follows, with the password you then
enter on the box. The same connection also lists the database's latest sessions and its slowest queries, for
Diagnose; each needs a little more than counting, and the box says which grant is missing when a part is empty
(the lines marked *optional* below; the user stays read-only). Live-tested on PostgreSQL 16, MySQL 8.0, MariaDB 11,
SQL Server 2022 and Oracle Free 23ai.

PostgreSQL (`pg_monitor` is needed to count: without it `pg_stat_activity` hides the other users' sessions, so the
count would only be the user's own and is left unknown):

```sql
CREATE ROLE aegis_ro LOGIN PASSWORD '<password>';
GRANT pg_monitor TO aegis_ro;
GRANT CONNECT ON DATABASE <database> TO aegis_ro;
```

Slow queries come from the `pg_stat_statements` extension, which must be loaded by the server
(`shared_preload_libraries = 'pg_stat_statements'`, then a restart) and created once in the database by a
superuser (`CREATE EXTENSION pg_stat_statements;`). `pg_monitor` lets the user read its statement text; without
it the sessions and the text are hidden and the box says so.

Oracle (the dollar signs are written `v_$` in a grant; both views are needed, without them the box is timed but shows
no connection count). Run the grants as `SYS` (for a pluggable database, connected to it, for example `FREEPDB1`):
`SYSTEM` may not grant on `SYS`'s views (`ORA-00942`). The box's *database* is the service name:

```sql
CREATE USER aegis_ro IDENTIFIED BY "<password>";
GRANT CREATE SESSION TO aegis_ro;
GRANT SELECT ON v_$session TO aegis_ro;
GRANT SELECT ON v_$parameter TO aegis_ro;
-- optional: the sessions' statements and the slowest queries (without it both are left out, with a note)
GRANT SELECT ON v_$sql TO aegis_ro;
```

MySQL / MariaDB (MariaDB uses these same lines; `SHOW GLOBAL STATUS` and `SHOW VARIABLES` need no privilege, so
`USAGE` is enough):

```sql
CREATE USER 'aegis_ro'@'%' IDENTIFIED BY '<password>';
GRANT USAGE ON *.* TO 'aegis_ro'@'%';
-- optional: other users' sessions, and the slowest statements (performance_schema must be ON)
GRANT PROCESS ON *.* TO 'aegis_ro'@'%';
GRANT SELECT ON performance_schema.* TO 'aegis_ro'@'%';
```

Aegis signs in without choosing a schema, so the box's *database* need not be granted to this user.

SQL Server (counting sessions needs `VIEW SERVER STATE`; without it `sys.dm_exec_sessions` lists only the user's own
session, so the count is left unknown):

```sql
CREATE LOGIN aegis_ro WITH PASSWORD = '<password>';
GRANT VIEW SERVER STATE TO aegis_ro;
```

`VIEW SERVER STATE` also lets it list the sessions and the slowest statements (those run in a user database;
the server's own telemetry is left out). Aegis signs in without choosing a database, so the login needs no user
in the application's database.

Give none of these users any other privilege: the security sweep flags a database user that could change data.

The signals service makes the application's Kafka topics when it first sees the application.

### Who to tell: Teams and Email boxes

A **Microsoft Teams** or **Email (SMTP)** box on an environment's saved map is told about that environment's
incidents, approvals and what the agents could not finish. A poller (Celery beat, every 15 seconds, in the `celery-worker` and `celery-beat`
containers) reads the incident timeline, so nothing else has to be set up and no workflow changes.

| What happened | Sent when |
| --- | --- |
| Incident opened | the incident's priority is at or above the box's *Notify from priority* (a Suspected incident, once confirmed) |
| Approval needed, escalated, expired | always, whatever the priority |
| Incident closed or resolved | only if the "opened" message was sent to that same box, and the priority passes |
| Code change needed (`code_fix_needed`) | always, whatever the priority: Planning found a defect in the product's code or SQL, and the incident waits for people (`AWAITING_CODE_FIX`) |
| The fix did not work (`verify_failed`) | the incident's priority passes. Verify's check failed after the fix ran; the message says whether Aegis tries again or people must take over |
| Fix record waiting for approval (`fix_record_pending`) | the incident's priority passes. A person approves or rejects it under Catalog, Fix records |
| Oversight flagged a serious problem (`oversight_serious`) | always, whatever the priority. It may be about a decision with no incident (a dismissal), so it can have no "Open in Aegis" link |

Fields: **Teams** takes the incoming webhook URL (a secret, `https://` only: a Workflows webhook or a channel
connector), a channel name and *Notify from priority*. **Email** takes the SMTP host, port, security (STARTTLS, TLS or
None), an optional user name and password (the password is a secret; it signs in only when both are given), the From
address, the To addresses (comma-separated, required) and *Notify from priority* (High if left alone). The Test button
posts a test card, or sends a one-line test message to the To addresses, so the real path is tried before you save.

**One email channel for every environment.** Instead of an Email box per map, an Admin can set up email once in
Settings, Notifications, Email (or with the `SMTP_*` values in `.env`, which apply where nothing is saved there):
the SMTP server and password (stored encrypted, never shown again), the From address, default recipients, and which
kinds of message above are mailed. It also mails the people involved when their address is known: the incident's
owner contact, an approval's requester, the approver of a code fix (only active people in People & roles).
Its emails carry the same text and an Open in Aegis link, with no Approve or Reject buttons. They are recorded and
retried like any other (box `settings-email` in `notification_deliveries`), and **Send test email** there sends a
test message with the saved settings. Saving starts the channel afresh: it mails nothing from before the save.

Each message has an **Open in Aegis** link: set `CONSOLE_BASE_URL` in `.env` (for example `https://aegis.rite.digital`)
and restart; the link goes to `<CONSOLE_BASE_URL>/#/incident/<id>`. Empty means messages carry no link.

A box is never told about anything older than 15 minutes, nor older than the map version it was saved in, so a new box
doesn't replay history. Each message is recorded in `notification_deliveries` before it is sent, so it goes out once
even if two polls overlap. A send that fails (wrong webhook, SMTP refused, no answer) is tried again 1, 2, 4 and 8
minutes later, then marked `gave_up`; a failing box never holds up another box. Errors are stored and logged as a
plain sentence with no webhook address or password.

To see what was sent: the `celery-worker` log has one line per message (`Notification sent: ...` or `Notification
failed: ...`), and an Admin can read the latest rows at `GET /api/v1/notifications/deliveries?limit=50` (status,
attempts, last error, the box and the incident). Ticketing and Grafana boxes are not yet sent to.

## 4. Restart and load

```bash
make up                                           # the worker picks up its topics and queues
make kb-load PRODUCT=OTHERAPP EVAL=1              # indexes a pack's catalog and runbooks from its files; runs its golden questions
                                                  # (or add runbooks under Catalog → Knowledge; a pack import sends its faults)
```

No rules and no learning are needed for errors to be reported. From the first day, an error or fatal line
whose pattern Aegis hasn't seen opens an incident (U01, LOW, Suspected), and repeats join it. Aegis never
learns from logs older than when it starts reading them, so errors that were already happening before the
application was added are reported too, the first time each appears. Spike and silence detection switch on
by themselves after `ANOMALY_MIN_BASELINE_DAYS` days of traffic. For an application that logs many errors that are normal, an Admin sets a **Quiet start for new
errors** (Settings → Apps, in hours): Aegis then only learns its error patterns for that long. **Lines before a
new error opens** raises how many times a pattern must appear first.

## 5. Check it

```bash
make eval-detection PRODUCT=OTHERAPP              # the Detect agent on its labelled set
make shadow-report PRODUCT=OTHERAPP               # once it has run in shadow for a while
```

Its incidents, dismissals and reviews show under its own name in the console. The weekly dismissal review samples
each application on its own.

## 6. Allow its actions

When its actions have been checked with the application's team, an Admin ticks them under **Governance → Actions allowed for
the application** and saves with a reason (`PUT /api/v1/products/{product}/allow-list`, audited as
ALLOW_LIST_CHANGED). Until then its incidents get solutions, but none is proposed to run. The gate still checks
every run: the kill switch, the environment's mode, a pause and the action's precondition.

## Commands that name an application

Every command about one application needs it named, so nothing falls back to RiteSync:
- `make set-mode`, `kb-load`, `eval-detection`, `export-missed` and `register-product`
  need `PRODUCT=`;
- `make shadow-report` takes it optionally, to report one application.
