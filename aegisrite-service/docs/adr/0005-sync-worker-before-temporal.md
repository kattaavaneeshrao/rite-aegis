# ADR 0005: A PostgreSQL-backed sync worker until Temporal arrives

Status: accepted (2026-10-11) · Relates to: TRD P5, §7.1

## Context
The TRD runs all scheduling and waiting in Temporal (no cron, no in-process timers). Temporal is not deployed yet and
the knowledge service must work in a plain Docker stack.

## Decision
`aegis-kb worker` claims queued runs from `ai.kb_sync_run` (`FOR UPDATE SKIP LOCKED`), heartbeats while running, and
`requeue_stale_sync_runs` returns runs from dead workers to the queue (failing them after 3 attempts). One queued or
running run per source (a partial unique index), so webhooks and API calls coalesce. **There is no scheduler**: runs
are requested by the API, a webhook, or the CLI.

The unit of work, `sync_source(...)`, is idempotent, reports progress through a heartbeat callback and stops when the
heartbeat says the run was cancelled. A Temporal Schedule + activity will call exactly this function (hourly per source,
per TRD §7.1); the table and worker are then removed.

## Consequences
Periodic refresh is not automatic until Temporal (or an external trigger) exists. Nothing in the pipeline depends on
the worker, so the swap touches only `ingest/worker.py` and the run endpoints.
