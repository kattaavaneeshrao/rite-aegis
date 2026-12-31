# Phase 1 Runbook: Shadow Healing

For whoever is on call for Aegis. Every failure here ends in "detect, but don't act" (TRD 18): in Phase 1 nothing executes anyway, so these are about keeping incidents and decisions flowing.

Commands assume LOCAL_STACK from the repository root. `docker compose …` below is short for `docker compose --env-file .env -f docker/docker-compose.yml …`.

| Symptom | Section |
|---|---|
| No new incidents appear | [Worker down](#worker-down), [Core down](#core-down) |
| Incidents show "Held: policy engine unavailable" | [OPA down](#opa-down) |
| Incidents show "Held: kill switch unreadable" | [Kill switch unreadable](#kill-switch-unreadable) |
| An incident stays Held after the cause is fixed | [Incident stuck Held](#incident-stuck-held) |
| Backend won't start; log says "Pack not loaded" | [Pack sync failure](#pack-sync-failure) |

---

## Worker down

**Signs.** `make ps` shows `aegis-worker` unhealthy or restarting. The API accepts detections (202), but no incident appears. The Agents API shows the remediation agent as `degraded`: no heartbeat for 2 minutes.

**What happens meanwhile.** Detections wait in Core and are processed when the worker returns. Nothing is lost.

**Do.**
1. `docker compose logs --tail 100 worker`.
2. A worker stops on purpose when one of its pollers fails, so the container restarts. Look for the first error above "Worker stopping".
3. If it can't reach the database or Core, fix that first (see below), then `docker compose restart worker`.

## Core down

**Signs.** `POST /incidents/events` answers 503 `CORE_UNAVAILABLE`. Closing an incident answers 503. `make ps` shows `aegis-core` unhealthy.

**What happens meanwhile.** The API refuses detections, and the caller retries. Detections arriving over Kafka stay on the topic: the consumer doesn't commit them, so they're delivered again once Core is back (TRD 18.4).

**Do.**
1. `docker compose logs --tail 100 core`. Core keeps its data in the `temporal` and `temporal_visibility` databases on `aegis-database`, so check that the database is healthy.
2. `docker compose restart core`, then wait for `make ps` to show it healthy. Its health check passes only once the namespace exists.
3. Optional: `make up PROFILE=tools` and open the Core UI on `CORE_UI_PORT` to see running incident workflows.

## OPA down

**Signs.** New decisions read "Held: policy engine unavailable" (gate reason `policy_unavailable`). Metric `aegis_gate_failures_total` is rising.

**What happens meanwhile.** Incidents are still raised. Each held incident retries its decision after 1, 2 and 5 minutes, then every 15 minutes. That is fail-closed by design (TRD P2).

**Do.**
1. `docker compose logs --tail 50 opa`. If it fails to load, a policy file is broken. Run `make policy-test`, which shows the error.
2. `docker compose restart opa`. Held incidents re-evaluate at their next retry; nothing else is needed.

## Kill switch unreadable

**Signs.** Decisions read "Held: kill switch unreadable". The kill switch row couldn't be read, so Aegis treats the switch as on (TRD 18.4).

**Do.**
1. Check the database is up: `make ps`.
2. Check the row exists. `GET /api/v1/killswitch` returns 500 `KILLSWITCH_MISSING` if it doesn't.
3. Restore it with an explicit decision. To recreate the row, audited:

   ```
   docker compose exec backend python -m app.cli killswitch --on --reason "Restored after outage" --by you@rite.digital
   ```

   Turn it off only when it should be off. Held incidents retry on their own.

## Incident stuck Held

**Signs.** An incident stays `HELD` after the kill switch was turned off or OPA recovered.

**Why.** A release signal can be missed if it arrives while the incident is being evaluated. Every held incident re-checks itself at least every 15 minutes, so it clears without help.

**Do, if it can't wait.**
- **Kill switch:** turning it off again signals every held incident to re-evaluate:

  ```
  docker compose exec backend python -m app.cli killswitch --off --reason "Re-release held incidents" --by you@rite.digital
  ```

- **No longer needed:** an Admin or Operator closes the incident with a reason from the console.

## Pack sync failure

**Signs.** The backend container restarts. Its log shows `Pack not loaded: backend/packs/<product>/<file>: <field>: <problem>`.

**Why.** A pack file is invalid, a rule maps to an action the pack doesn't define, or a pack names a product that isn't registered. The backend refuses to start rather than run with a half-loaded catalog.

**Do.**
1. Fix the file and field the message names. `backend/packs/schemas/pack.schema.json` defines what's allowed.
2. Check locally with `python -m pytest tests/test_packs.py` in `backend/`.
3. Rebuild and start: `make up`.
