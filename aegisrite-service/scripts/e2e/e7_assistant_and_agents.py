# ruff: noqa: T201
"""Scenario E7: the Assistant and the seven agents.

From PLAN.md:
  "E7 Assistant: Ask Aegis, commentary and shift report still work; the Agents page shows
  seven agents with real run counts."

Endpoints used (all checked against backend/app/api/v1):
  - `GET  /api/v1/agents`                          the registry
  - `GET  /api/v1/agents/{key}/runs?limit=`        run history, newest first (limit 1 to 200)
  - `POST /api/v1/ask/stream`                      Ask Aegis: NDJSON events, ends with `answer`
  - `GET  /api/v1/health/commentary?product=&environment=`   latest commentary, or null
  - `GET  /api/v1/reports?product=&environment=`   shift reports, newest first

Read-only by default, apart from the Ask turn (it is a real question to the model and writes one
Assistant run). `--generate` also asks for a new commentary and a new shift report and waits for
them: both call the model.
"""

import argparse
import sys
import time

from client import AegisClient, ApiError
from flow import remember

EXPECTED_AGENTS = ["detect", "diagnose", "planning", "verify", "oversight", "audit", "assistant"]
# Listed on the registry but not part of the seven (PLAN.md: Coding stays planned).
ALLOWED_EXTRA = {"coding"}
OLD_KEYS = {"detection", "solution", "remediation", "ai"}
QUESTION = "How many incidents are open right now, and is anything waiting for approval?"


def _run_count(client: AegisClient, key: str) -> int:
    """Runs on record, up to 200 (the API's page: a busy agent shows 200)."""
    runs = client.get_data(f"/api/v1/agents/{key}/runs", limit=200)
    return len(runs)


def _newest_run(client: AegisClient, key: str) -> str | None:
    """The id of the agent's newest run: it changes when the agent runs again."""
    runs = client.get_data(f"/api/v1/agents/{key}/runs", limit=1)
    return str(runs[0]["id"]) if runs else None


def _generate(client: AegisClient) -> list[str]:
    """Ask for a fresh commentary and a shift report; return the problems found."""
    problems: list[str] = []
    here = {"product": client.product, "environment": client.environment}

    before = client.get_data("/api/v1/health/commentary", **here)
    refresh = (
        "/api/v1/health/commentary:refresh"
        f"?product={client.product}&environment={client.environment}"
    )
    started = client.post_data(refresh, {}, ok=(202,))
    print(f"  commentary refresh started: workflow {started.get('workflow_id')}")
    deadline = time.time() + 240
    fresh = None
    while time.time() < deadline:
        latest = client.get_data("/api/v1/health/commentary", **here)
        if latest and (not before or latest["created_at"] != before["created_at"]):
            fresh = latest
            break
        time.sleep(5)
    if fresh is None:
        problems.append("no new commentary within 240 s")
    else:
        print(f"  new commentary: status={fresh['status']} model={fresh.get('model')}")
        if fresh["status"] != "written":
            problems.append(f"commentary status is {fresh['status']}: {fresh.get('reason')}")

    reports_before = len(client.get_data("/api/v1/reports", **here))
    gen = client.post_data("/api/v1/reports:generate", here, ok=(202,))
    print(f"  shift report started: workflow {gen.get('workflow_id')}")
    deadline = time.time() + 300
    report = None
    while time.time() < deadline:
        reports = client.get_data("/api/v1/reports", **here)
        if len(reports) > reports_before:
            report = reports[0]
            break
        time.sleep(5)
    if report is None:
        problems.append("no new shift report within 300 s")
    else:
        print(f"  new shift report: status={report['status']} model={report.get('model')}")
        if report["status"] != "written":
            problems.append(f"shift report status is {report['status']}: {report.get('reason')}")
    return problems


def run_e7(dry_run: bool = False, generate: bool = False) -> str:
    """Run scenario E7 step by step."""
    print("=== SCENARIO E7: Assistant and the seven agents ===")
    if dry_run:
        print("STEP 1: [dry-run] would sign in (POST /api/v1/auth/login)")
        print(f"STEP 2: [dry-run] would GET /api/v1/agents and expect {EXPECTED_AGENTS}")
        print("STEP 3: [dry-run] would GET /api/v1/agents/{key}/runs?limit=200 for each")
        print("STEP 4: [dry-run] would POST /api/v1/ask/stream and expect an `answer` event")
        print("        [dry-run] and the Assistant's run count to go up by one")
        print("STEP 5: [dry-run] would GET /api/v1/health/commentary")
        print("STEP 6: [dry-run] would GET /api/v1/reports")
        if generate:
            print("STEP 7: [dry-run] would refresh the commentary and generate a shift report")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    client = AegisClient()
    session = client.login()
    print(f"STEP 1: signed in as {session.get('email')}")
    problems: list[str] = []

    agents = client.get_data("/api/v1/agents")
    by_key = {a["key"]: a for a in agents}
    print(f"STEP 2: registry has {len(by_key)} agents: {sorted(by_key)}")
    for key in EXPECTED_AGENTS:
        a = by_key.get(key)
        if a is None:
            problems.append(f"agent {key} is missing")
            continue
        print(
            f"  {key:10s} status={a['status']:8s} model={a.get('ai_model') or '-':22s} "
            f"decisions_24h={a['decisions_24h']}"
        )
    extra = set(by_key) - set(EXPECTED_AGENTS) - ALLOWED_EXTRA
    if extra:
        problems.append(f"unexpected agents on the registry: {sorted(extra)}")
    if set(by_key) & OLD_KEYS:
        problems.append(f"old agent keys still listed: {sorted(set(by_key) & OLD_KEYS)}")

    print("STEP 3: run counts (up to 200 shown)")
    counts = {}
    for key in EXPECTED_AGENTS:
        if key in by_key:
            counts[key] = _run_count(client, key)
            shown = f"{counts[key]}" if counts[key] < 200 else "200+ (the page limit)"
            print(f"  {key:10s} {shown} runs")
            if counts[key] == 0:
                problems.append(f"agent {key} has no recorded runs (E1 to E6 should have made some)")

    print("STEP 4: Ask Aegis")
    try:
        newest_before = _newest_run(client, "assistant")
        events = client.ask(QUESTION)
        kinds = [e.get("type") for e in events]
        print(f"  events: {kinds}")
        answers = [e for e in events if e.get("type") == "answer"]
        errors = [e for e in events if e.get("type") == "error"]
        if errors:
            problems.append(f"Ask Aegis answered with an error: {errors[0].get('text')}")
        elif not answers:
            problems.append("Ask Aegis gave no answer event")
        else:
            print(f"  answer: {str(answers[0].get('text'))[:300]!r}")
        newest_after = _newest_run(client, "assistant")
        print(f"  assistant's newest run: {newest_before} -> {newest_after}")
        if newest_after == newest_before:
            problems.append("the Ask turn did not add an Assistant run")
    except ApiError as exc:
        problems.append(f"Ask Aegis failed: {exc}")

    print("STEP 5: health commentary")
    here = {"product": client.product, "environment": client.environment}
    commentary = client.get_data("/api/v1/health/commentary", **here)
    print(f"  latest: {commentary['status'] if commentary else 'none written yet'}")

    print("STEP 6: shift reports")
    reports = client.get_data("/api/v1/reports", **here)
    print(f"  {len(reports)} reports")

    if generate:
        print("STEP 7: new commentary and shift report")
        problems += _generate(client)

    remember("E7", {"run_counts": counts, "problems": problems})
    if problems:
        for p in problems:
            print(f"  PROBLEM: {p}")
        print("RESULT: FAIL")
        return "FAIL"
    print("RESULT: PASS")
    return "PASS"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E7: Assistant and agents")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    parser.add_argument(
        "--generate",
        action="store_true",
        help="Also write a new commentary and a shift report (both call the model)",
    )
    args = parser.parse_args()
    outcome = run_e7(dry_run=args.dry_run, generate=args.generate)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
