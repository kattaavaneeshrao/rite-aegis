# Backfilling past incidents into the knowledge base

The 7-day watch and "Confirm resolved" write an incident's fix to the knowledge base as it ends.
Incidents that ended before that existed (or by another route) are not there, so the agents cannot
find them as past fixes. The backfill writes them, through the same push
(`KnowledgeAdmin.push_fix`, kb's `fix` kind).

What is written, per incident: the problem, the cause (the latest accepted diagnosis, else the
incident's reasoning), the diagnosis steps, the actions taken, the pull request link if there is
one, and how it ended. Free text is redacted first.

## Rules

- RESOLVED and CLOSED incidents only. Dismissed, migrated and approval-rejected ones are not fixes
  and are left out.
- Once per incident. A row in `kb_backfill_markers` records each one. Incidents the watch or
  Verify already wrote are marked and skipped. An incident with no diagnosis, no action and no pull
  request has nothing to write: it is marked and reported as `skipped_no_detail`.
- In batches, oldest first: `--limit` (default 50, at most 500). Run it again for the next batch;
  the result says how many remain.
- `--dry-run` sends and marks nothing and says what would be written.
- Audited: one `KB_BACKFILL_RUN` block per run, dry runs included, with the reason.
- If the knowledge base cannot take a record, the run stops there and says why. What was written
  stays written; run it again when the knowledge base is back.

## Command line

Inside the backend container:

```
python -m app.cli backfill-kb --reason "Backfill the past incidents" --dry-run
python -m app.cli backfill-kb --reason "Backfill the past incidents" --limit 100
python -m app.cli backfill-kb --reason "Only RiteSync" --product RITESYNC --by you@rite.digital
```

## Console API

`POST /api/v1/knowledge-base:backfill` (Admin, recent sign-in):

```
{ "reason": "Backfill the past incidents", "limit": 50, "dry_run": true, "product": null }
```

The answer: `written` (incident keys, or the ones that would be), `skipped_no_detail`,
`already_in_kb`, `failed`, `error`, `remaining`.
