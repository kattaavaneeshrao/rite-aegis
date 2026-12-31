# ruff: noqa: T201
"""Scenario E1: a known fault, from detection to a resolved incident and a fix record in the KB.

From PLAN.md:
  "E1 known fault (RiteSync table fault) -> Diagnose -> Planning -> approval -> action ->
  Verify -> resolved -> fix record -> approve -> in KB."

What it does (live):
  1. A person (the sender, an Operator) sends an F01 event: a 502 from BI Publisher on a table.
  2. Diagnose runs (cause, scope), then Planning proposes the rule's plan (A01) and it waits for a
     person. The sender can not approve it (403 SELF_APPROVAL), so the Admin approves.
  3. The action runs on the test kit, the incident goes VERIFYING for the quiet window, Verify
     passes and the incident is RESOLVED (`ran_verified`).
  4. A fix record is drafted; the Admin approves it and it reaches the knowledge base
     (`kb_pushed` turns true).

The test kit must be registered as the actions box and in mode `normal`
(`make testkit-register`, `make testkit-mode MODE=normal`). `--dry-run` prints the steps only.
"""

import argparse
import random
import sys
import time
from datetime import UTC, datetime

from client import ApiError, detection_event
from flow import (
    APPROVAL_REASON,
    Report,
    close_leftovers,
    decide,
    plan_codes,
    plan_rounds,
    set_testkit_mode,
    sign_in,
    testkit_mode,
    timeline,
    verification,
    wait_for_approval,
    wait_for_event,
    wait_for_status,
)

TABLES = ["INV_SUPPLY", "OE_ORDER_LINES_ALL", "RCV_SHIPMENT_LINES", "MTL_ONHAND_QUANTITIES"]


def f01_line(table: str, request_id: str) -> str:
    """An F01 log line in the JSON shape of RiteSync's own loader lines."""
    return (
        '{"level":"ERROR","service":"ritesync-loader","event":"bip.extract",'
        f'"errorCode":"RS-BIP-502","table":"{table}","requestId":"{request_id}",'
        '"rootCause":"502 Error: Bad Gateway"}'
    )


def run_e1(dry_run: bool = False) -> str:
    """Run scenario E1 step by step."""
    table = random.choice(TABLES)
    event = detection_event(
        "e1",
        rule_id="F01",
        entity=table,
        summary=f"502 Error: Bad Gateway while extracting {table}",
        lines=[f01_line(table, str(random.randint(1000, 9999)))],
    )
    if dry_run:
        print("=== SCENARIO E1: known fault, end to end ===")
        print("STEP 1: [dry-run] sign in as the sender (Operator) and as the Admin (approves)")
        print("STEP 2: [dry-run] the test kit answers GET /testkit/mode: normal")
        print(f"STEP 3: [dry-run] POST /api/v1/incidents/events (F01, entity {table})")
        print(f"        event_id={event['event_id']}; 202 {{event_id, workflow_id, grouping_key}}")
        print("STEP 4: [dry-run] timeline DIAGNOSE_STARTED, DIAGNOSE_COMPLETED, PLAN_PROPOSED;")
        print("        GET /incidents/{id}/solution has the cause and the scope")
        print("STEP 5: [dry-run] GET /incidents/{id}/approvals: a pending A01; the Admin approves")
        print("STEP 6: [dry-run] EXECUTING, then VERIFYING; GET /incidents/{id}/verification")
        print("STEP 7: [dry-run] VERIFY_PASSED, RESOLVED / ran_verified, FIX_RECORD_DRAFTED")
        print("STEP 8: [dry-run] POST /fix-records/{id}:approve, kb_pushed turns true")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    rep = Report("E1", "known fault, end to end")
    rep.step("sign in")
    admin, sender = sign_in()
    mode = testkit_mode()
    if mode != "normal":
        print(f"  test kit mode is {mode}: setting normal")
        set_testkit_mode("normal")
    rep.check(testkit_mode() == "normal", "test kit is in mode normal")

    try:
        rep.step(f"send an F01 event for {table}")
        close_leftovers(admin, "F01", table)
        sent_at = datetime.now(UTC)
        accepted = sender.ingest_event(event)
        print(f"  accepted: workflow {accepted.get('workflow_id')}")
        incident = sender.find_incident("F01", table, since=sent_at)
        iid = str(incident["id"])
        rep.fact("incident_id", iid)
        rep.fact("incident_key", incident.get("incident_key"))
        print(f"  incident {incident.get('incident_key')} ({iid}), status {incident['status']}")
        rep.timed("event_to_incident")

        rep.step("Diagnose, then Planning proposes a plan and it waits for a person")
        approval = wait_for_approval(admin, iid, timeout_s=600)
        rep.timed("incident_to_pending_approval")
        types = [e["type"] for e in timeline(admin, iid)]
        rep.check("DIAGNOSE_COMPLETED" in types, "Diagnose completed before the plan")
        rep.check("PLAN_PROPOSED" in types, "Planning proposed a plan (PLAN_PROPOSED)")
        if "DIAGNOSE_COMPLETED" in types and "PLAN_PROPOSED" in types:
            rep.check(
                types.index("DIAGNOSE_COMPLETED") < types.index("PLAN_PROPOSED"),
                "Diagnose finished before Planning proposed",
            )
        solution = admin.get_data(f"/api/v1/incidents/{iid}/solution")
        scope = solution.get("scope") or {}
        print(f"  Diagnose: source={solution.get('source')} cause={str(solution.get('cause'))[:160]!r}")
        print(f"  scope keys: {sorted(scope)} model={solution.get('model')}")
        rep.check(bool(solution.get("cause")), "Diagnose gave a cause")
        rep.check(bool(scope), "Diagnose gave a scope (affected boxes, related incidents)")
        rounds = plan_rounds(admin, iid)
        rep.check(len(rounds) >= 1, f"{len(rounds)} Planning round(s)")
        first = rounds[0]
        print(
            f"  plan: kind={first['plan_kind']} steps={plan_codes(first)} "
            f"fit={first.get('fit_score')} tier={first.get('tier')}"
        )
        rep.check(first["plan_kind"] == "action_plan", "Planning proposed an action plan")
        rep.check(plan_codes(approval) == ["A01"], f"the approval is for A01: {plan_codes(approval)}")
        rep.fact("plan", plan_codes(approval))
        rep.fact("fit_score", first.get("fit_score"))
        rep.fact("tier", first.get("tier"))

        rep.step("the sender can not approve; the Admin does")
        if sender is not admin:
            try:
                decide(sender, approval, True, APPROVAL_REASON)
                rep.check(False, "the sender was refused (SELF_APPROVAL)")
            except ApiError as exc:
                rep.check(exc.code == "SELF_APPROVAL", f"the sender was refused: {exc.code}")
        decided = decide(admin, approval, True, APPROVAL_REASON)
        rep.check(decided["approval"]["state"] == "approved", "the approval is approved")
        rep.timed("approval_to_decision")

        rep.step("the action runs on the test kit, then Verify watches the quiet window")
        wait_for_event(admin, iid, "VERIFY_STARTED", timeout_s=300)
        rep.timed("decision_to_verify_started")
        runs = admin.get_data(f"/api/v1/incidents/{iid}/actions")
        print(f"  action runs: {[(r['action_code'], r['status']) for r in runs]}")
        rep.check(
            bool(runs) and all(r["status"] == "succeeded" for r in runs),
            "every action run succeeded on the test kit",
        )
        ver = verification(admin, iid)
        rep.check(ver is not None and ver["state"] == "checking", "Verify is checking")
        if ver:
            rep.fact("window_seconds", ver["window_seconds"])
            print(f"  window {ver['window_seconds']} s, checks: {[c['kind'] for c in ver['checks']]}")

        rep.step("Verify passes and the incident is resolved")
        final = wait_for_status(admin, iid, {"RESOLVED", "FAILED", "CLOSED"}, timeout_s=600)
        rep.timed("verify_window")
        rep.check(final["status"] == "RESOLVED", f"status is {final['status']}")
        rep.check(final.get("outcome") == "ran_verified", f"outcome is {final.get('outcome')}")
        ver = verification(admin, iid)
        if ver:
            print(f"  verification: state={ver['state']} next={ver['next']}")
            for c in ver["checks"]:
                print(f"    {c['status']:15s} {c['kind']:10s} {c['name']}")
            rep.check(ver["state"] == "verified" and ver["next"] == "resolved", "Verify verified")
            rep.fact("checks", ver["checks"])

        rep.step("the fix record is drafted; the Admin approves it; it reaches the KB")
        wait_for_event(admin, iid, "FIX_RECORD_DRAFTED", timeout_s=180)
        record = None
        deadline = time.time() + 60
        while record is None and time.time() < deadline:
            rows = admin.get_data("/api/v1/fix-records", limit=200)
            record = next((r for r in rows if str(r["incident_id"]) == iid), None)
            time.sleep(2)
        rep.timed("resolved_to_fix_record")
        if not rep.check(record is not None, "a fix record exists for the incident"):
            return rep.finish()
        assert record is not None
        print(
            f"  fix record {record['id']}: drafted_by={record['drafted_by']} "
            f"status={record['status']} title={record['title']!r}"
        )
        rep.fact("fix_record_id", record["id"])
        rep.fact("fix_record_drafted_by", record["drafted_by"])
        rep.check(record["status"] == "pending", "the fix record is pending")
        approved = admin.post_data(
            f"/api/v1/fix-records/{record['id']}:approve",
            {"reason": "Aegis v2 end-to-end validation: the record matches what happened"},
        )
        rep.check(approved["status"] == "approved", "the fix record is approved")
        pushed = bool(approved.get("kb_pushed"))
        deadline = time.time() + 240
        while not pushed and time.time() < deadline:
            time.sleep(10)
            pushed = bool(admin.get_data(f"/api/v1/fix-records/{record['id']}").get("kb_pushed"))
        rep.check(pushed, "kb_pushed is true (the record is in the knowledge base)")
        rep.timed("fix_record_to_kb")
    except (ApiError, TimeoutError, AssertionError) as exc:
        rep.check(False, f"{type(exc).__name__}: {exc}")
    return rep.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E1: known fault")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    args = parser.parse_args()
    outcome = run_e1(dry_run=args.dry_run)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
