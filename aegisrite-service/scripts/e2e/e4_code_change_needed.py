# ruff: noqa: T201
"""Scenario E4: a fault whose answer is a code change.

From PLAN.md:
  "E4 a fault whose answer is a code change -> AWAITING_CODE_FIX with the note."

What it does (live): the sender sends a U01 event whose evidence is a generated extraction query
that names a column that does not exist (the case `plan-codechange-syntax` of the planning set).
No catalog action can change the query, so Planning answers `code_change_needed`: the incident
goes to AWAITING_CODE_FIX with the note, the timeline has CODE_CHANGE_NEEDED, no approval is asked
for, and a `code_fix_needed` notification is recorded.
"""

import argparse
import sys
from datetime import UTC, datetime

from client import ApiError, detection_event
from flow import (
    Report,
    close_leftovers,
    check_notification,
    pending_approval,
    plan_rounds,
    sign_in,
    timeline,
    wait_for_status,
)

ENTITY = "GL_CODE_COMBINATIONS"
LINE = (
    '{"level":"ERROR","service":"ritesync-loader","event":"source.query",'
    '"table":"GL_CODE_COMBINATIONS","requestId":"5104","rootCause":"SQLException: ORA-00904: '
    "'CHART_OF_ACCOUNTS_ID': invalid identifier in generated SQL extraction query\"}"
)


def run_e4(dry_run: bool = False) -> str:
    """Run scenario E4 step by step."""
    event = detection_event(
        "e4",
        rule_id="U01",
        entity=ENTITY,
        summary=f"ORA-00904: invalid identifier in the generated extraction query for {ENTITY}",
        lines=[LINE],
    )
    if dry_run:
        print("=== SCENARIO E4: a fault that needs a code change ===")
        print("STEP 1: [dry-run] sign in as the sender (Operator) and as the Admin")
        print(f"STEP 2: [dry-run] POST /api/v1/incidents/events (U01, entity {ENTITY})")
        print(f"        event_id={event['event_id']}")
        print("STEP 3: [dry-run] Diagnose names the generated query as the cause")
        print("STEP 4: [dry-run] Planning answers code_change_needed (GET /incidents/{id}/plans)")
        print("STEP 5: [dry-run] status AWAITING_CODE_FIX; CODE_CHANGE_NEEDED on the timeline;")
        print("        no approval pending; a code_fix_needed notification")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    rep = Report("E4", "a fault that needs a code change")
    rep.step("sign in")
    admin, sender = sign_in()
    try:
        rep.step(f"send a U01 event for {ENTITY}")
        close_leftovers(admin, "U01", ENTITY)
        sent_at = datetime.now(UTC)
        sender.ingest_event(event)
        incident = sender.find_incident("U01", ENTITY, since=sent_at)
        iid = str(incident["id"])
        rep.fact("incident_id", iid)
        rep.fact("incident_key", incident.get("incident_key"))
        print(f"  incident {incident.get('incident_key')} ({iid}), status {incident['status']}")
        rep.timed("event_to_incident")

        rep.step("Planning answers with a code change; the incident waits for the code fix")
        final = wait_for_status(admin, iid, {"AWAITING_CODE_FIX", "AWAITING_APPROVAL"}, 600)
        rep.timed("incident_to_code_fix")
        rep.check(final["status"] == "AWAITING_CODE_FIX", f"status is {final['status']}")
        rounds = plan_rounds(admin, iid)
        rep.check(len(rounds) >= 1, f"{len(rounds)} Planning round(s)")
        if rounds:
            last = rounds[-1]
            note = str(last.get("code_change") or "")
            print(f"  plan kind: {last['plan_kind']}; note: {note[:300]!r}")
            rep.check(last["plan_kind"] == "code_change_needed", "Planning: code_change_needed")
            rep.check(bool(note.strip()), "the round carries the code-change note")
            rep.check(not last["steps"], "no action steps in the answer")
            rep.fact("note", note)
        types = [e["type"] for e in timeline(admin, iid)]
        print(f"  timeline: {types}")
        rep.check("CODE_CHANGE_NEEDED" in types, "CODE_CHANGE_NEEDED is on the timeline")
        rep.check(pending_approval(admin, iid) is None, "no approval was asked for")
        solution = admin.get_data(f"/api/v1/incidents/{iid}/solution")
        print(f"  Diagnose: {str(solution.get('cause'))[:200]!r}")
        rep.check(bool(solution.get("cause")), "Diagnose gave a cause")
        check_notification(rep, admin, iid, "code_fix_needed", "code_fix_needed notification")
    except (ApiError, TimeoutError, AssertionError) as exc:
        rep.check(False, f"{type(exc).__name__}: {exc}")
    return rep.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E4: code change needed")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    args = parser.parse_args()
    outcome = run_e4(dry_run=args.dry_run)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
