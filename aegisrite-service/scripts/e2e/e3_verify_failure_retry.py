# ruff: noqa: T201
"""Scenario E3: a fix that does not work, Verify fails, one retry through Diagnose, then people.

From PLAN.md:
  "E3 a fix that does not work (test endpoint 'no effect') -> Verify fails -> retry through
  Diagnose -> fails again -> waits for people."

What it does (live):
  1. The test kit goes to mode `no_effect`: its actions report success and change nothing.
  2. The sender sends an F01 event; Diagnose, Planning and the Admin's approval follow as in E1.
  3. The action "succeeds" and Verify opens its window. The fault is still there, so the
     product logs the same error again: the sender sends the same F01 event once more (the
     table actions of the test kit are simulated, so the repeat is how the fault shows itself;
     a repeat of the rule ends the quiet window as a failure, API-v2.md "Verify").
  4. First failure: `VERIFY_FAILED`, `VERIFY_RETRY`, the incident is OPEN again and goes through
     Diagnose, Planning and a person once more.
  5. The second attempt fails the same way: `VERIFY_GAVE_UP`, status FAILED (`ran_failed`),
     nothing pending: the incident waits for people (and a `verify_failed` notification exists
     when the System Map has a Teams or Email box).
  6. The test kit is put back to `normal` whatever happened.
"""

import argparse
import sys
import time
from datetime import UTC, datetime

from client import AegisClient, ApiError, detection_event
from flow import (
    APPROVAL_REASON,
    Report,
    close_leftovers,
    decide,
    check_notification,
    pending_approval,
    set_testkit_mode,
    sign_in,
    testkit_mode,
    timeline,
    verification,
    wait_for_approval,
    wait_for_event,
    wait_for_status,
)

TABLE = "OE_ORDER_LINES_ALL"


def repeat_fault(sender: AegisClient, table: str, request_id: str) -> None:
    """The product logs the same error again: the same F01 for the same table."""
    line = (
        '{"level":"ERROR","service":"ritesync-loader","event":"bip.extract",'
        f'"errorCode":"RS-BIP-502","table":"{table}","requestId":"{request_id}",'
        '"rootCause":"502 Error: Bad Gateway"}'
    )
    sender.ingest_event(
        detection_event(
            "e3",
            rule_id="F01",
            entity=table,
            summary=f"502 Error: Bad Gateway while extracting {table}",
            lines=[line],
        )
    )


def run_e3(dry_run: bool = False) -> str:
    """Run scenario E3 step by step."""
    first = detection_event(
        "e3",
        rule_id="F01",
        entity=TABLE,
        summary=f"502 Error: Bad Gateway while extracting {TABLE}",
        lines=['{"level":"ERROR","service":"ritesync-loader","table":"' + TABLE + '"}'],
    )
    if dry_run:
        print("=== SCENARIO E3: ineffective fix, Verify retry, then people ===")
        print("STEP 1: [dry-run] sign in as the sender (Operator) and as the Admin (approves)")
        print("STEP 2: [dry-run] test kit POST /testkit/mode no_effect (success, nothing changes)")
        print(f"STEP 3: [dry-run] POST /api/v1/incidents/events (F01, entity {TABLE})")
        print(f"        event_id={first['event_id']}")
        print("STEP 4: [dry-run] Diagnose, Planning, the Admin approves A01; the test kit says ok")
        print("STEP 5: [dry-run] VERIFY_STARTED; the fault shows again (the same F01 is sent)")
        print("STEP 6: [dry-run] VERIFY_FAILED, VERIFY_RETRY; Diagnose, Planning, approval again")
        print("STEP 7: [dry-run] second attempt fails: VERIFY_GAVE_UP, status FAILED, no approval")
        print("STEP 8: [dry-run] a verify_failed notification; test kit back to normal")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    rep = Report("E3", "ineffective fix, Verify retry, then people")
    rep.step("sign in")
    admin, sender = sign_in()
    try:
        rep.step("test kit to mode no_effect")
        set_testkit_mode("no_effect")
        rep.check(testkit_mode() == "no_effect", "test kit is in mode no_effect")

        rep.step(f"send an F01 event for {TABLE}")
        close_leftovers(admin, "F01", TABLE)
        sent_at = datetime.now(UTC)
        repeat_fault(sender, TABLE, "7101")
        incident = sender.find_incident("F01", TABLE, since=sent_at)
        iid = str(incident["id"])
        rep.fact("incident_id", iid)
        rep.fact("incident_key", incident.get("incident_key"))
        print(f"  incident {incident.get('incident_key')} ({iid}), status {incident['status']}")
        rep.timed("event_to_incident")

        for attempt in (1, 2):
            rep.step(f"attempt {attempt}: plan, approval, action, then the fault shows again")
            seen = {a["id"] for a in admin.get_data(f"/api/v1/incidents/{iid}/approvals")}
            approval = wait_for_approval(admin, iid, timeout_s=600)
            rep.check(approval["id"] not in seen, "a new approval was asked for")
            rep.timed(f"attempt{attempt}_to_pending_approval")
            decide(admin, approval, True, APPROVAL_REASON)
            wait_for_event(admin, iid, "VERIFY_STARTED", count=attempt, timeout_s=300)
            ver = verification(admin, iid)
            rep.check(
                ver is not None and ver["attempt"] == attempt and ver["state"] == "checking",
                f"Verify attempt {attempt} is checking",
            )
            runs = admin.get_data(f"/api/v1/incidents/{iid}/actions")
            rep.check(
                bool(runs) and runs[-1]["status"] == "succeeded",
                "the test kit reported success (and changed nothing)",
            )
            time.sleep(10)  # a moment into the window
            repeat_fault(sender, TABLE, f"710{attempt + 1}")
            print("  the fault showed again: the same F01 was sent")
            wait_for_event(admin, iid, "VERIFY_FAILED", count=attempt, timeout_s=240)
            rep.timed(f"attempt{attempt}_verify_failed")
            ver = verification(admin, iid)
            if ver:
                failed = [c["name"] for c in ver["checks"] if c["status"] == "failed"]
                print(f"  verification: state={ver['state']} next={ver['next']} failed={failed}")
                rep.check(ver["state"] == "failed", f"attempt {attempt} failed")
                want = "retry_diagnose" if attempt == 1 else "waiting_for_people"
                rep.check(ver["next"] == want, f"next is {want}: {ver['next']}")

        rep.step("the second failure gives up: FAILED, waiting for people")
        wait_for_event(admin, iid, "VERIFY_GAVE_UP", timeout_s=120)
        final = wait_for_status(admin, iid, {"FAILED"}, timeout_s=120)
        types = [e["type"] for e in timeline(admin, iid)]
        print(f"  status {final['status']} outcome {final.get('outcome')}")
        rep.check(final.get("outcome") == "ran_failed", f"outcome is {final.get('outcome')}")
        rep.check(types.count("VERIFY_RETRY") == 1, "one VERIFY_RETRY")
        rep.check(types.count("VERIFY_GAVE_UP") == 1, "one VERIFY_GAVE_UP")
        rep.check(
            types.count("DIAGNOSE_COMPLETED") >= 2,
            f"Diagnose ran again on the retry ({types.count('DIAGNOSE_COMPLETED')} runs)",
        )
        time.sleep(15)
        rep.check(pending_approval(admin, iid) is None, "nothing is pending: it waits for people")
        rep.check(
            admin.get_incident(iid)["status"] == "FAILED", "still FAILED after the wait (no retry)"
        )
        check_notification(rep, admin, iid, "verify_failed", "verify_failed notification")
        rep.timed("gave_up")
    except (ApiError, TimeoutError, AssertionError) as exc:
        rep.check(False, f"{type(exc).__name__}: {exc}")
    finally:
        print("STEP: put the test kit back to normal")
        set_testkit_mode("normal")
        print(f"  test kit mode: {testkit_mode()}")
        if testkit_mode() != "normal":
            rep.problems.append("the test kit is not back in mode normal")
    return rep.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E3: Verify failure and retry")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    args = parser.parse_args()
    outcome = run_e3(dry_run=args.dry_run)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
