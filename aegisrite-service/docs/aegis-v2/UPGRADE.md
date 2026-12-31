# Upgrading from main to Aegis v2

For a stack that runs `main` and should run the `aegis-v2` branch of `aegisrite-service` and `aegisrite-web`. For what v2
is, see the [README](../../README.md#the-agents-and-the-incident-flow-aegis-v2); for the settings, the
[runbook](../../docker/README.md#the-agents-settings).

## Before

1. **Back up the database.** It holds Aegis's data and Core's workflow state (the `temporal` and `temporal_visibility`
   databases) and the knowledge base's metadata. From the repository root:

   ```bash
   docker exec aegis-database pg_dumpall -U aegis > aegis-backup.sql    # the user is POSTGRES_USER
   ```

   Keep `.env` and `.secrets/` as they are: the upgrade does not change them. The knowledge base's vectors (Qdrant) are not
   touched by the migrations and are not in this backup.
1. Nothing new is required in `.env`: every new setting has a default. Compare `.env` with `.env.example` if you want to
   set any of them ([the list](../../docker/README.md#the-agents-settings)).

## Deploy

1. In both repositories: `git fetch && git checkout aegis-v2 && git pull`. The console must come from the same branch: it
   uses the new agent keys, and an older console does not match this backend.
1. `make up`. It rebuilds the images; the backend applies the migrations `0051` to `0057` before it serves (the same as any
   migration), the worker creates the new schedules (`oversight-review`, `audit-review`) and the console is rebuilt.
1. `make ps` should show `0057_oversight_audit (head)`.
1. In the console, as an Admin, under **Agents & AI Models**: link a model to **Verify** and **Audit** (they start with
   none). Oversight keeps the link it had. Detect, Diagnose, Planning and Assistant keep theirs.

Incidents that are running keep running. The incident workflow's changes are behind `workflow.patched`, so a workflow
already in flight replays the steps it took as they ran, and the steps it reaches after the upgrade use the new flow: an old
incident whose fix is approved after the upgrade goes through Verify like a new one.

## What changes for people

- **Agents are renamed.** The history stays readable under the new names; the audit ledger is immutable, so its old blocks
  keep the old actor names.

  | Before | Now |
  |---|---|
  | Detection | Detect |
  | Solution ("Suggested solution") | Diagnose ("Diagnosis") |
  | Remediation | Planning |
  | AI | Assistant |
  | Oversight (the hourly ledger check) | Audit (the hourly ledger check, and a weekly review) |
  | | Oversight is now a new job: it reviews every decision |
  | | Verify is new |

  The pauses set on Oversight moved to Audit with the ledger check. The agents' keys changed (`detect`, `diagnose`,
  `planning`, `assistant`, `audit`, `verify`), so anything that calls `/api/v1/agents/{key}` by the old key must change.
  The feature flags `remediation.propose` and `remediation.execute` are now `planning.propose` and `planning.execute`.
- **Incident page.** A Diagnosis panel (with the scope and a suggested merge), a Planning panel (each round of the plan), a
  **Verify** panel (the checks, the window, the result and the attempt) and an Oversight line. New states: **Verifying**
  (after the product reports success) and **Waiting for a code fix**.
- **Resolved comes later.** An incident is resolved only after Verify's window (`VERIFY_WINDOW_SECONDS`, 10 minutes) passes
  with no check failing. A fix that does not hold sends the incident back to Diagnose once, then to people.
- **Rejecting a plan.** The reject dialog takes a reason and/or an instruction for Planning, which plans again (up to 3 rounds).
- **Catalog → Fix records.** What Verify learned from each fix that held, waiting for a person to approve it into the knowledge
  base (the Catalog item in the side bar shows the count). Only incidents resolved after the upgrade have one.
- **Review → Oversight.** The review of every decision made after the upgrade, with a badge for serious reviews nobody has
  marked. Decisions from before the upgrade are not reviewed.
- **Audit Ledger → Interval reviews.** The Audit agent's report on a sample of closed incidents, Detect's dismissals and
  Oversight's verdicts (weekly, Monday 06:00 India time). An Admin can run one at once. The ledger tab is as before.
- **More messages** to the Teams and Email boxes: `code_fix_needed`, `verify_failed`, `fix_record_pending` and
  `oversight_serious` ([who to tell](../runbooks/adding-an-application.md#who-to-tell-teams-and-email-boxes)).

## Rollback

Restoring the backup is the safe way back. Core's histories of incidents that ran under v2 hold steps `main` does not know, so
do not point `main` at a database that v2 has moved forward.

1. `make down`, then `git checkout main` in both repositories.
1. Remove the database volume (`docker volume rm aegis_database_data`; the name starts with the compose project, which is
   `aegis` unless `STACK` is set) and start only the database: `docker compose --env-file .env -f docker/docker-compose.yml up -d --wait database`.
1. Restore: `docker exec -i aegis-database psql -U aegis -d postgres < aegis-backup.sql`. Messages that a role or a database
   already exists are expected.
1. `make up`.

Everything recorded after the backup is lost. If no incident has been through the v2 flow, the migrations can also be undone
in place, before checking out `main`: `docker exec aegis-backend alembic downgrade 0050_notification_deliveries`. The
downgrades are tested, and they delete what v2 wrote (verifications, fix records, Oversight reviews, Audit reports, and the
runs, steps and findings of those agents).
