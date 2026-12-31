# ruff: noqa: T201
"""Scenario E5: kill switch on, hold, release.

From PLAN.md:
  "E5 kill switch on -> hold -> release -> gate checks again -> runs."

What the code does (backend/app/api/v1/killswitch.py, services/killswitch_service.py):
  - `GET  /api/v1/killswitch`            any signed-in person: {on, reason, changed_by, changed_at}
  - `POST /api/v1/killswitch:activate`   Admin, Operator, On-Call, SecOps; body {"reason": ...}
                                         (3 to 500 characters); answers the same four fields.
                                         Answers an error when it is already on.
  - `POST /api/v1/killswitch:release`    Admin who signed in recently; body {"reason": ...};
                                         answers {killswitch: {...}, incidents_signalled: N}.
                                         Held incidents receive the `killswitch_released` signal
                                         and the decision gate evaluates them again.
  - While it is on, the gate returns HOLD (check 1) and the incident status is HELD.

Default run: the switch alone (on, read back, off, read back). It never leaves the switch on:
the release is in a `finally`, and the run fails if the final read shows it still on.
`--with-incident` adds the hold itself: the sender (a second person, see flow.py) sends one F01
detection event while the switch is on, the incident must be HELD at gate check 1; after the
release the gate checks again, the plan reaches a person, the Admin approves, the action runs on
the test kit and Verify opens its window ("release -> gate checks again -> runs"). That sends a
real event to the environment, so it is opt-in.
"""

import argparse
import sys
import time
from datetime import UTC, datetime

from client import AegisClient, ApiError, detection_event
from flow import (
    APPROVAL_REASON,
    close_leftovers,
    decide,
    plan_codes,
    remember,
    sign_in,
    testkit_mode,
    wait_for_approval,
    wait_for_event,
)


def _state(client: AegisClient) -> dict[str, object]:
    data = client.get_data("/api/v1/killswitch")
    return data if isinstance(data, dict) else {}


def _hold_part(client: AegisClient, sender: AegisClient) -> str:
    """The incident side of E5, while the switch is on: the incident is HELD at gate check 1."""
    entity = "MTL_SYSTEM_ITEMS_B"
    line = (
        '{"level":"ERROR","service":"ritesync-loader","event":"bip.extract",'
        f'"errorCode":"RS-BIP-502","table":"{entity}","requestId":"8101",'
        '"rootCause":"502 Error: Bad Gateway"}'
    )
    event = detection_event(
        "e5",
        rule_id="F01",
        entity=entity,
        summary=f"502 Error: Bad Gateway while extracting {entity}",
        lines=[line],
        product=client.product,
        environment=client.environment,
    )
    close_leftovers(client, "F01", entity)
    print(f"STEP 4: send an F01 event for {entity} while the switch is on")
    sent_at = datetime.now(UTC)
    accepted = sender.ingest_event(event)
    print(f"  accepted: workflow {accepted.get('workflow_id')}")
    incident = sender.find_incident("F01", entity, since=sent_at)
    incident_id = str(incident["id"])
    held = client.wait_for(incident_id, lambda i: i.get("status") == "HELD", timeout_s=300)
    print(f"STEP 5: incident {incident_id} is {held['status']} (outcome {held.get('outcome')})")
    decisions = client.get_data(f"/api/v1/incidents/{incident_id}/decisions")
    first = [d for d in decisions if d.get("outcome") == "HOLD"]
    if not first or first[0].get("check_no") != 1:
        raise AssertionError(f"Expected a HOLD decision at check 1, got {decisions}")
    print("  gate decision: HOLD at check 1 (kill switch)")
    return incident_id


def _after_release(client: AegisClient, incident_id: str) -> None:
    """After the release the held incident is evaluated again: it leaves HELD, the plan reaches a
    person, and once the Admin approves it the action runs and Verify opens its window."""
    moved = client.wait_for(incident_id, lambda i: i.get("status") != "HELD", timeout_s=300)
    decisions = client.get_data(f"/api/v1/incidents/{incident_id}/decisions")
    print(f"STEP 8: incident left HELD, now {moved['status']}; {len(decisions)} gate decisions")
    if len(decisions) < 2:
        raise AssertionError("Expected a second gate decision after the release")
    approval = wait_for_approval(client, incident_id, timeout_s=600)
    print(f"  the gate asks a person again: plan {plan_codes(approval)}")
    decide(client, approval, True, APPROVAL_REASON)
    wait_for_event(client, incident_id, "VERIFY_STARTED", timeout_s=300)
    runs = client.get_data(f"/api/v1/incidents/{incident_id}/actions")
    print(f"STEP 9: approved; action runs: {[(r['action_code'], r['status']) for r in runs]}")
    if not runs or runs[-1]["status"] != "succeeded":
        raise AssertionError("the approved action did not run on the test kit")


def run_e5(dry_run: bool = False, with_incident: bool = False) -> str:
    """Run scenario E5 step by step."""
    print("=== SCENARIO E5: Kill switch on, hold, release ===")
    if dry_run:
        print("STEP 1: [dry-run] would POST /api/v1/auth/login and keep the CSRF token")
        print("STEP 2: [dry-run] would GET /api/v1/killswitch and stop if it is already on")
        print('STEP 3: [dry-run] would POST /api/v1/killswitch:activate {"reason": ...}')
        print("        [dry-run] and read GET /api/v1/killswitch: on=true")
        if with_incident:
            print("STEP 4: [dry-run] would send an F01 detection event; incident goes HELD")
        print('STEP 6: [dry-run] would POST /api/v1/killswitch:release {"reason": ...}')
        print("STEP 7: [dry-run] would read GET /api/v1/killswitch: on=false")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    started = time.time()
    timings: dict[str, float] = {}
    if with_incident:
        client, sender = sign_in()
        if testkit_mode() != "normal":
            print(f"test kit mode is {testkit_mode()}, not normal: the action would not run")
            print("RESULT: FAIL")
            return "FAIL"
    else:
        client = AegisClient()
        client.login()
        sender = client
    print(f"STEP 1: signed in as {client.email}")

    before = _state(client)
    print(f"STEP 2: kill switch now: on={before.get('on')}, reason={before.get('reason')!r}")
    if before.get("on"):
        print("  It is already ON, so someone else is using it. Not touching it.")
        print("RESULT: FAIL")
        return "FAIL"

    activated = False
    incident_id: str | None = None
    problem: str | None = None
    try:
        state = client.post_data(
            "/api/v1/killswitch:activate", {"reason": "E5 test: hold all actions"}
        )
        activated = True
        print(f"STEP 3: activated: on={state.get('on')} by {state.get('changed_by')}")
        now = _state(client)
        if now.get("on") is not True:
            raise AssertionError(f"GET /killswitch says on={now.get('on')} after activate")
        print("  read back: on=True")
        if with_incident:
            incident_id = _hold_part(client, sender)
            timings["on_to_held"] = round(time.time() - started, 1)
    except (ApiError, AssertionError, TimeoutError) as exc:
        problem = f"{type(exc).__name__}: {exc}"
        print(f"  problem: {problem}")
    finally:
        if activated:
            print("STEP 6: release the kill switch")
            try:
                released = client.post_data(
                    "/api/v1/killswitch:release",
                    {"reason": "E5 test: release and let held incidents re-evaluate"},
                )
                print(f"  released; incidents signalled: {released.get('incidents_signalled')}")
            except ApiError as exc:
                problem = problem or f"release failed: {exc}"
                print(f"  RELEASE FAILED: {exc}. Release it by hand in the console.")

    if incident_id and not problem:
        released_at = time.time()
        try:
            _after_release(client, incident_id)
            timings["release_to_action"] = round(time.time() - released_at, 1)
        except (ApiError, AssertionError, TimeoutError) as exc:
            problem = f"{type(exc).__name__}: {exc}"

    timings["total"] = round(time.time() - started, 1)
    if with_incident:
        remember("E5", {"incident_id": incident_id, "timings": timings, "problem": problem})
    print(f"  [timing] {timings}")
    final = _state(client)
    print(f"STEP 7: final read: on={final.get('on')}, reason={final.get('reason')!r}")
    if final.get("on") is not False:
        problem = problem or "kill switch is still on at the end"
    if problem:
        print(f"RESULT: FAIL ({problem})")
        return "FAIL"
    print("RESULT: PASS")
    return "PASS"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E5: kill switch")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    parser.add_argument(
        "--with-incident",
        action="store_true",
        help="Also send an F01 event while the switch is on and check the incident is HELD",
    )
    args = parser.parse_args()
    outcome = run_e5(dry_run=args.dry_run, with_incident=args.with_incident)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
