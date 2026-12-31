# ruff: noqa: T201
"""Scenario E2: a new anomaly, a person rejects the plan with an instruction, Planning re-plans.

From PLAN.md:
  "E2 new anomaly -> Planning proposes -> person rejects with an instruction -> re-plan follows
  it -> approve -> action."

What it does (live):
  1. The sender sends a U01 event (no rule describes it): a unique-constraint error while the
     loader merges PO_LINES_ALL (the case `plan-rejection-follow-rewind` of the planning set).
  2. Diagnose and Planning run; the plan waits for a person.
  3. A third person (the reviewer) rejects it with an instruction that differs from the plan:
     a shorter rewind of the watermark (A04), no initial load (A03)
     (`POST /approvals/{id}:reject` with `instruction`).
  4. Planning plans again (`REPLAN_REQUESTED`, round 2). The new plan must follow the
     instruction (A04 with the new `max_rewind_hours`, no A03) and go to a person again.
  5. The Admin approves (whoever gave the instruction asked for the plan and can not), the
     action runs on the test kit and Verify resolves the incident.
"""

import argparse
import sys
from datetime import UTC, datetime
from typing import Any

from client import AegisClient, ApiError, detection_event
from flow import (
    APPROVAL_REASON,
    Report,
    close_leftovers,
    decide,
    pending_approval,
    plan_codes,
    plan_rounds,
    set_testkit_mode,
    sign_in,
    sign_in_reviewer,
    testkit_mode,
    wait_for_approval,
    wait_for_event,
    wait_for_status,
    wait_until,
)

ENTITY = "PO_LINES_ALL"


def instruction_for(hours: str | None) -> tuple[str, str]:
    """(the instruction, the hours it asks for): a rewind window other than the rejected plan's."""
    wanted = "12" if hours != "12" else "6"
    return (
        f"Do not run an initial load (A03): PO_LINES_ALL is too large. Rewind the watermark by "
        f"only {wanted} hours (A04): a longer rewind reloads too much of the table.",
        wanted,
    )


LINE = (
    '{"level":"ERROR","service":"ritesync-loader","event":"target.merge","table":"PO_LINES_ALL",'
    '"requestId":"6105","rootCause":"ORA-00001: unique constraint (PO_LINES_ALL_PK) violated '
    'while merging PO_LINES_ALL"}'
)


def run_e2(dry_run: bool = False) -> str:
    """Run scenario E2 step by step."""
    event = detection_event(
        "e2",
        rule_id="U01",
        entity=ENTITY,
        summary=f"ORA-00001: unique constraint violated while merging {ENTITY}",
        lines=[LINE],
    )
    if dry_run:
        print("=== SCENARIO E2: new anomaly, rejection with an instruction ===")
        print("STEP 1: [dry-run] sign in as the sender (Operator) and as the Admin (decides)")
        print(f"STEP 2: [dry-run] POST /api/v1/incidents/events (U01, entity {ENTITY})")
        print(f"        event_id={event['event_id']}: a new anomaly, no rule describes it")
        print("STEP 3: [dry-run] Diagnose, then Planning proposes a plan; a pending approval")
        print("STEP 4: [dry-run] the reviewer: POST /approvals/{id}:reject with an instruction")
        print(f"        such as {instruction_for('24')[0]!r}")
        print("STEP 5: [dry-run] REPLAN_REQUESTED; GET /incidents/{id}/plans has round 2 with the")
        print("        instruction: A04 with the new max_rewind_hours, no A03; a new approval")
        print("STEP 6: [dry-run] POST /approvals/{id}:approve; the action runs on the test kit")
        print("STEP 7: [dry-run] VERIFYING, then RESOLVED")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    rep = Report("E2", "new anomaly, rejection with an instruction")
    rep.step("sign in")
    admin, sender = sign_in()
    reviewer = sign_in_reviewer()
    if testkit_mode() != "normal":
        set_testkit_mode("normal")
    rep.check(testkit_mode() == "normal", "test kit is in mode normal")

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

        rep.step("Planning proposes a plan for the anomaly and it waits for a person")
        first_approval = wait_for_approval(admin, iid, timeout_s=600)
        rep.timed("incident_to_first_plan")
        rounds = plan_rounds(admin, iid)
        first = rounds[0]
        print(
            f"  round 1: kind={first['plan_kind']} steps={plan_codes(first)} "
            f"params={[s['parameters'] for s in first['steps']]} fit={first.get('fit_score')} "
            f"tier={first.get('tier')}"
        )
        rep.fact("round1", {"steps": plan_codes(first), "fit": first.get("fit_score")})
        rep.check(first["plan_kind"] == "action_plan", "the first plan is an action plan")

        steps1 = first["steps"]
        hours1 = steps1[0]["parameters"].get("max_rewind_hours") if steps1 else None
        instruction, wanted = instruction_for(hours1)
        rep.step("the reviewer rejects it with an instruction (the Admin approves the new plan)")
        print(f"  instruction: {instruction!r}")
        decided = decide(reviewer, first_approval, False, "Too heavy for this table", instruction)
        rep.check(decided["approval"]["state"] == "rejected", "the approval is rejected")
        wait_for_event(admin, iid, "REPLAN_REQUESTED", timeout_s=120)
        rep.timed("rejection_to_replan_requested")

        rep.step("Planning plans again; the new plan must follow the instruction")

        def newer(client: AegisClient, incident_id: str) -> dict[str, Any] | None:
            found = pending_approval(client, incident_id)
            return found if found and found["id"] != first_approval["id"] else None

        second_approval = wait_until(admin, iid, "second pending approval", newer, 600)
        rep.timed("replan")
        rounds = plan_rounds(admin, iid)
        rep.check(len(rounds) >= 2, f"{len(rounds)} Planning rounds")
        second = rounds[-1]
        codes = plan_codes(second)
        params = [s["parameters"] for s in second["steps"]]
        print(
            f"  round {second['round']}: kind={second['plan_kind']} steps={codes} params={params} "
            f"fit={second.get('fit_score')} tier={second.get('tier')}"
        )
        print(f"  instruction on the round: {second.get('instruction')!r}")
        rep.fact("round2", {"steps": codes, "params": params, "tier": second.get("tier")})
        rep.check(second.get("instruction") == instruction, "the round records the instruction")
        rep.check("A03" not in codes, "no initial load (A03) in the new plan")
        rep.check("A04" in codes, f"the new plan rewinds the watermark (A04): {codes}")
        hours = [p.get("max_rewind_hours") for p in params if "max_rewind_hours" in p]
        rep.check(hours == [wanted], f"max_rewind_hours is {wanted} as asked: {hours}")
        rep.check(
            params != [s["parameters"] for s in first["steps"]],
            "the plan differs from the rejected one",
        )

        rep.step("the Admin approves the new plan; the action runs; Verify resolves it")
        try:
            decide(reviewer, second_approval, True, APPROVAL_REASON)
            rep.check(False, "the person who gave the instruction was refused (SELF_APPROVAL)")
        except ApiError as exc:
            rep.check(exc.code == "SELF_APPROVAL", f"the instruction's author was refused: {exc.code}")
        decided = decide(admin, second_approval, True, APPROVAL_REASON)
        rep.check(decided["approval"]["state"] == "approved", "the new approval is approved")
        wait_for_event(admin, iid, "VERIFY_STARTED", timeout_s=300)
        runs = admin.get_data(f"/api/v1/incidents/{iid}/actions")
        print(f"  action runs: {[(r['action_code'], r['status']) for r in runs]}")
        # The rejected plan's run is abandoned; the approved plan's run is the last one.
        rep.check(
            bool(runs)
            and runs[-1]["status"] == "succeeded"
            and all(r["status"] == "abandoned" for r in runs[:-1]),
            "the approved action ran on the test kit (the rejected plan's run was abandoned)",
        )
        rep.timed("approval_to_verify_started")
        final = wait_for_status(admin, iid, {"RESOLVED", "FAILED", "CLOSED"}, timeout_s=600)
        rep.timed("verify_window")
        rep.check(final["status"] == "RESOLVED", f"status is {final['status']}")
    except (ApiError, TimeoutError, AssertionError) as exc:
        rep.check(False, f"{type(exc).__name__}: {exc}")
    return rep.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E2: new anomaly and re-plan")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    args = parser.parse_args()
    outcome = run_e2(dry_run=args.dry_run)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
