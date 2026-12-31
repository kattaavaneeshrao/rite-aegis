# ruff: noqa: T201
"""Scenario E8: a database from `main` upgrades to v2 and the old data still reads.

The upgrade itself (rebuilding the images and starting them) is done by a person, because it
changes the stack. This script does the checks that can be done through the API afterwards, and
prints the steps that cannot (database and image level) as a checklist.

Automated, read-only:
  - the registry lists the seven agents (and no old key: detection, solution, remediation, ai)
  - every incident lists, and its detail, timeline and decisions all answer 200
  - no decision shows an old agent key (stored `remediation` rows are mapped when read, by
    `app/core/agent_keys.py`)
  - `--expect-incidents N`: the incident count is still N (take N before the upgrade)
  - `--snapshot FILE`: write the incident list (id, status, rule, decision count) as JSON, to
    compare a run before and after
  - `--docker`: also run `alembic current` in the backend container and expect the head
    (the revision must be 0053 or later: later packages add migrations)

Manual (the checklist below): backup, `alembic downgrade -1` and `upgrade head` on a copy, the
console pages.
"""

import argparse
import json
import subprocess
import sys

from client import AegisClient, ApiError

EXPECTED_AGENTS = {"detect", "diagnose", "planning", "verify", "oversight", "audit", "assistant"}
OLD_KEYS = {"detection", "solution", "remediation", "ai"}
FIRST_V2_HEAD = 53  # 0053_agent_step_rationale: the last migration of phase 1
BACKEND_CONTAINER = "aegis-backend"

CHECKLIST = [
    "Before: note `alembic current`, the agents (key, model), the incident count and the run "
    "counts per agent; run this script with --snapshot before.json.",
    "Back up the database (or use a copy of the main database).",
    "Rebuild the Aegis images from the v2 code and recreate the backend first: it applies "
    "migrations 0051, 0052 and 0053 as it starts. Then the worker, signals, celery and web.",
    "`alembic current` shows the head (0053_agent_step_rationale or later); "
    "`alembic heads` shows one.",
    "On a copy: `alembic downgrade -1` then `alembic upgrade head` both succeed.",
    "Agent rows were re-keyed: model links, run counts and the agent's pause rows moved with them; "
    "the sealed model key is byte for byte the same.",
    "After: run this script with --expect-incidents N --snapshot after.json and compare the two.",
    "Open the console: Agents page lists seven agents; an old incident opens without an error.",
]


def _alembic_current() -> str:
    proc = subprocess.run(
        ["docker", "exec", BACKEND_CONTAINER, "alembic", "current"],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = [
        x.strip()
        for x in (proc.stdout + proc.stderr).splitlines()
        if x.strip() and not x.startswith(("INFO", "WARN"))
    ]
    return lines[-1] if lines else "(no output)"


def run_e8(
    dry_run: bool = False,
    expect_incidents: int | None = None,
    snapshot: str | None = None,
    docker: bool = False,
) -> str:
    """Run the automated checks and print the checklist."""
    print("=== SCENARIO E8: upgrade from main to v2 ===")
    print("Checklist (the rebuild and the database steps are done by a person):")
    for i, step in enumerate(CHECKLIST, start=1):
        print(f"  {i}. {step}")
    if dry_run:
        print("[dry-run] would run the API checks above against the live stack")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    client = AegisClient()
    session = client.login()
    print(f"Signed in as {session.get('email')}")
    problems: list[str] = []

    keys = {a["key"] for a in client.get_data("/api/v1/agents")}
    print(f"CHECK agents: {sorted(keys)}")
    missing = EXPECTED_AGENTS - keys
    if missing:
        problems.append(f"missing agents: {sorted(missing)}")
    if keys & OLD_KEYS:
        problems.append(f"old agent keys listed: {sorted(keys & OLD_KEYS)}")

    incidents = client.list_incidents(scope="all", state="all")
    print(f"CHECK incidents: {len(incidents)} listed")
    if expect_incidents is not None and len(incidents) != expect_incidents:
        problems.append(f"expected {expect_incidents} incidents, found {len(incidents)}")
    rows: dict[str, dict[str, object]] = {}
    old_decision_keys = 0
    for inc in incidents:
        iid = inc["id"]
        try:
            client.get_incident(iid)
            client.get_data(f"/api/v1/incidents/{iid}/timeline")
            decisions = client.get_data(f"/api/v1/incidents/{iid}/decisions")
        except ApiError as exc:
            problems.append(f"incident {iid} is not readable: {exc}")
            continue
        old_decision_keys += sum(1 for d in decisions if d.get("agent_key") in OLD_KEYS)
        rows[iid] = {
            "status": inc.get("status"),
            "rule": inc.get("rule_id"),
            "decisions": len(decisions),
        }
    print(
        f"CHECK readable: {len(rows)} of {len(incidents)} incidents answer "
        "detail, timeline and decisions"
    )
    if old_decision_keys:
        problems.append(f"{old_decision_keys} decisions still show an old agent key")
    if snapshot:
        with open(snapshot, "w", encoding="utf-8") as f:
            json.dump({"incident_count": len(incidents), "incidents": rows}, f, indent=1)
        print(f"Snapshot written to {snapshot}")

    if docker:
        current = _alembic_current()
        print(f"CHECK alembic current: {current}")
        revision = current.split("_", 1)[0]
        if "(head)" not in current or not revision.isdigit() or int(revision) < FIRST_V2_HEAD:
            problems.append(f"alembic current is {current!r}, expected 0053 or later (head)")

    for p in problems:
        print(f"  PROBLEM: {p}")
    print("Automated API checks only; the checklist's other steps are done by hand.")
    outcome = "FAIL" if problems else "PASS"
    print(f"RESULT: {outcome}")
    return outcome


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E8: upgrade checks")
    parser.add_argument("--dry-run", action="store_true", help="Print the checklist, send nothing")
    parser.add_argument("--expect-incidents", type=int, help="Incident count before the upgrade")
    parser.add_argument("--snapshot", help="Write the incident list to this JSON file")
    parser.add_argument("--docker", action="store_true", help="Also check `alembic current`")
    args = parser.parse_args()
    outcome = run_e8(args.dry_run, args.expect_incidents, args.snapshot, args.docker)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
