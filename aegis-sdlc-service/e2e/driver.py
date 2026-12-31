"""Drives one incident through the e2e stack and prints the report (standard library only).

It plays the two humans of the flow: Aegis (submits the approved fix through the Public API gateway, reads the item and the
ledgers through it) and the reviewer on GitHub (merges the pull request once CI is green on it). Everything else is the
real service.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime

AEGIS = f"http://127.0.0.1:{os.environ.get('PORT_AEGIS', '19000')}"
GITHUB = f"http://127.0.0.1:{os.environ.get('PORT_GITHUB', '19100')}"
APP = f"http://127.0.0.1:{os.environ.get('PORT_APP', '18200')}"
SDLC = f"http://127.0.0.1:{os.environ.get('PORT_SDLC', '18000')}"
GATEWAY = f"http://127.0.0.1:{os.environ.get('PORT_GATEWAY', '18080')}"
OWNER, REPO = os.environ.get("DEMO_REPO", "acme/shop-totals").split("/")
SCENARIOS = {  # name -> incident key (the same keys fake Aegis uses)
    "code-fix": "INC-DEMO-1", "closure": "INC-DEMO-2", "review-rework": "INC-DEMO-3",
    "environment": "INC-ENV-1", "not-reproducible": "INC-NOREPRO-1",
    "app-down": "INC-APPDOWN-1", "app-down-env": "INC-APPDOWNENV-1",
}
SCENARIO = "code-fix"
INCIDENT = SCENARIOS[SCENARIO]
CHECKS: list[tuple[bool, str]] = []
TIMEOUT_S = int(os.environ.get("E2E_TIMEOUT_SECONDS", str(45 * 60)))
TERMINAL = {"REJECTED", "NOT_REPRODUCIBLE", "RESOLVED", "CLOSED", "FAILED", "CANCELLED"}
APP_DOWN = ("app-down", "app-down-env")
WAITING_FOR_PERSON = {"ENVIRONMENT_ISSUE", "NEEDS_INFO"}


def http(method: str, url: str, body: bytes | None = None, timeout: float = 130) -> tuple[int, str]:
    request = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": "application/json"} if body else {})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc)


def aegis_call(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    from urllib.parse import quote

    status, text = http("POST", f"{AEGIS}/_aegis/call?method={method}&path={quote(path, safe='')}", json.dumps(body).encode() if body is not None else b"")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, {"raw": text}


def say(message: str) -> None:
    print(f"{datetime.now().strftime('%H:%M:%S')} {message}", flush=True)


def wait_ready(what: str, url: str, limit: int = 180) -> None:
    end = time.time() + limit
    while time.time() < end:
        if http("GET", url, timeout=5)[0] == 200:
            say(f"ready: {what}")
            return
        time.sleep(2)
    say(f"NOT READY: {what} ({url})")
    sys.exit(2)


def check(ok: bool, what: str) -> bool:
    CHECKS.append((ok, what))
    say(f"CHECK {'PASS' if ok else 'FAIL'}: {what}")
    return ok


def events_of(kind: str) -> list[dict]:
    _, text = http("GET", f"{AEGIS}/_aegis/events")
    return [event for event in json.loads(text) if event.get("type") == kind]


def wait_event(kind: str, seconds: int = 120) -> list[dict]:
    """Events are delivered by a sweep a few seconds after the decision."""
    end = time.time() + seconds
    while True:
        found = events_of(kind)
        if found or time.time() > end:
            return found
        time.sleep(3)


def get_item(item_id: str) -> dict:
    return aegis_call("GET", f"/v1/work-items/{item_id}")[1].get("data") or {}


def wait_status(item_id: str, wanted: set[str], seconds: int = 180) -> dict:
    end = time.time() + seconds
    while True:
        item = get_item(item_id)
        if item.get("status") in wanted or time.time() > end:
            return item
        time.sleep(3)


def sub_ledger() -> dict:
    return aegis_call("GET", f"/v1/incidents/{INCIDENT}/sub-ledger")[1].get("data") or {}


def audit_entries() -> list[dict]:
    entries: list[dict] = []
    cursor = 0
    while True:
        data = aegis_call("GET", f"/v1/incidents/{INCIDENT}/audit-ledger?cursor={cursor}&limit=500")[1].get("data") or {}
        batch = data.get("entries") or []
        entries += batch
        cursor = data.get("next_cursor")
        if not cursor or not batch:
            return entries


def closure_entries() -> list[dict]:
    return [entry for entry in audit_entries() if entry.get("decision") == "incident_closure"]


def scenario_checks(item_id: str, item: dict) -> None:
    """The expected end state of each scenario, checked after the item stopped."""
    say(f"== checks for scenario {SCENARIO} ==")
    if SCENARIO in ("environment", "app-down-env"):
        check(item.get("status") == "ENVIRONMENT_ISSUE", f"Pre QA ended in ENVIRONMENT_ISSUE (got {item.get('status')})")
        issue = wait_event("environment_issue")
        check(bool(issue), "event environment_issue arrived at fake Aegis")
        if issue:
            say(f"environment_issue event data: {json.dumps(issue[0].get('data'))[:600]}")
        if SCENARIO == "app-down-env":
            data = (issue[0].get("data") if issue else None) or {}
            down = data.get("app_down") or {}
            check(data.get("reproduced_on") == "sandbox (app down)", f"the event says it was reproduced on the sandbox (got {data.get('reproduced_on')})")
            check(down.get("started_in_sandbox") is True, "the same commit started fine in the sandbox")
            check(bool(down.get("likely_causes")), "the event lists likely causes from the log lines")
            check(not events_of("not_reproducible"), "no not_reproducible event was sent")
        check(not item.get("pr_number"), "no pull request was opened")
        if item.get("status") != "ENVIRONMENT_ISSUE":
            return
        note = {"by": "ops.team", "note": "PAYMENTS_URL set on the deployed app"}
        code, _ = aegis_call("POST", f"/v1/work-items/{item_id}/environment-resolved", note)
        check(code in (200, 202), f"POST environment-resolved through the gateway answered {code}")
        item.update(wait_status(item_id, {"CLOSED"}))
        check(item.get("status") == "CLOSED", f"item is CLOSED (got {item.get('status')})")
        check(item.get("reason") == "environment_resolved", f"reason is environment_resolved (got {item.get('reason')})")
        closed = wait_event("closed")
        check(bool(closed), "event closed arrived at fake Aegis")
        if closed:
            say(f"closed event data: {json.dumps(closed[0].get('data'))[:300]}")
        code, _ = aegis_call("POST", f"/v1/work-items/{item_id}/environment-resolved", {"by": "ops.team", "note": "again"})
        check(code == 409, f"a second environment-resolved is refused with 409 (got {code})")
    elif SCENARIO == "not-reproducible":
        check(item.get("status") == "NOT_REPRODUCIBLE", f"Pre QA ended in NOT_REPRODUCIBLE (got {item.get('status')})")
        found = wait_event("not_reproducible")
        check(bool(found), "event not_reproducible arrived at fake Aegis")
        if found:
            say(f"not_reproducible event data: {json.dumps(found[0].get('data'))[:600]}")
        check(not item.get("pr_number"), "no pull request was opened")
        check(item.get("reproducible") is False, f"reproducible is false (got {item.get('reproducible')})")
        _, state = http("GET", f"{GITHUB}/_admin/state")
        check(not (json.loads(state).get("pulls") or {}).get(f"{OWNER}/{REPO}"), "mock GitHub holds no pull request")
    else:  # code-fix, closure, review-rework, app-down
        check(item.get("status") == "RESOLVED", f"the incident reached RESOLVED (got {item.get('status')})")
        if SCENARIO == "app-down":
            pre_qa = (item.get("summary") or {}).get("pre_qa") or {}
            check(pre_qa.get("reproduced_on") == "sandbox (app down)", f"Pre QA recorded reproduced_on (got {pre_qa.get('reproduced_on')})")
            check(item.get("reproducible") is True, f"reproducible is true (got {item.get('reproducible')})")
            check(not events_of("not_reproducible"), "no not_reproducible event was sent")
            code, _ = http("GET", f"{APP}/healthz", timeout=10)
            check(code == 200, f"the deployed app answers its health check after the fix (got {code})")
            _, total_after = http("GET", f"{APP}/total?items=3,4,5")
            check('"total": 12' in total_after, f"GET /total?items=3,4,5 answers 12 (got {total_after.strip()[:60]})")
        if SCENARIO == "review-rework":
            rework = events_of("rework")
            say(f"rework events: {len(rework)}, work item round: {item.get('round')}")
            check(bool(rework) or (item.get("round") or 1) > 1, "the Code reviewer requested changes at least once (rework happened)")
        if SCENARIO == "closure" and item.get("status") == "RESOLVED":
            before = len(audit_entries())
            body = {"status": "closed", "by": "aegis-oversight", "note": "7 days without recurrence"}
            code, _ = aegis_call("POST", f"/v1/incidents/{INCIDENT}/closure", body)
            check(code == 200, f"POST closure(closed) answered {code}")
            led = sub_ledger()
            say(f"sub ledger after closed: status={led.get('status')} closure={json.dumps((led.get('data') or {}).get('closure'))[:200]}")
            check(led.get("status") == "closed", f"sub ledger status is closed (got {led.get('status')})")
            closure = (led.get("data") or {}).get("closure") or {}
            check(closure.get("status") == "closed" and closure.get("by") == "aegis-oversight", "closure recorded in the sub ledger with its author")
            entries = audit_entries()
            mine = [entry for entry in entries if entry.get("decision") == "incident_closure"]
            check(len(entries) == before + 1 and len(mine) == 1, f"audit ledger has the closure entry ({before} -> {len(entries)} entries, {len(mine)} closure)")
            body = {"status": "reopened", "by": "aegis-oversight", "note": "the problem came back"}
            code, _ = aegis_call("POST", f"/v1/incidents/{INCIDENT}/closure", body)
            check(code == 200, f"POST closure(reopened) answered {code}")
            led = sub_ledger()
            check(led.get("status") == "reopened", f"sub ledger status is reopened (got {led.get('status')})")
            check(len(closure_entries()) == 2, f"audit ledger has both closure entries (got {len(closure_entries())})")
            code, _ = aegis_call("POST", "/v1/incidents/INC-NOPE-0/closure", {"status": "closed", "by": "aegis-oversight"})
            check(code == 404, f"closure of an unknown incident answers 404 (got {code})")


def main() -> int:
    started = time.time()
    wait_ready("gateway", f"{GATEWAY}/healthz")
    wait_ready("sdlc api", f"{SDLC}/readyz")
    wait_ready("fake aegis", f"{AEGIS}/healthz")
    wait_ready("mock github", f"{GITHUB}/healthz")
    if SCENARIO in APP_DOWN:
        code, _ = http("GET", f"{APP}/healthz", timeout=5)
        check(code != 200, f"the deployed app is down before the incident (health check answered {code})")
    else:
        wait_ready("demo app", f"{APP}/version")
        _, before = http("GET", f"{APP}/total?items=3,4,5")
        _, version_before = http("GET", f"{APP}/version")
        say(f"BEFORE: GET /total?items=3,4,5 -> {before.strip()} (expected total 12); /version {version_before.strip()[:12]}")

    status, text = http("POST", f"{AEGIS}/_aegis/submit", b"{}")
    say(f"SUBMIT via gateway: HTTP {status} {text[:300]}")
    if status not in (200, 202):
        return 1
    item_id = json.loads(text)["data"]["id"]

    last, merged, shown = "", False, {}
    while time.time() - started < TIMEOUT_S:
        code, doc = aegis_call("GET", f"/v1/work-items/{item_id}")
        if code != 200:
            say(f"poll answered {code}: {str(doc)[:200]}")
            time.sleep(5)
            continue
        item = doc["data"]
        marker = f"{item['status']} -> {item.get('next_status')} round {item['round']}"
        if marker != last:
            say(f"STATUS {marker}  pr={item.get('pr_number')} reason={item.get('reason')}")
            last = marker
        shown = item
        if item["status"] == "DONE" and item.get("pr_number") and not merged:
            say(f"CI is green on pull request #{item['pr_number']}; the reviewer merges it on GitHub")
            code, text = http("POST", f"{GITHUB}/_admin/merge", json.dumps({"owner": OWNER, "repo": REPO, "number": item["pr_number"], "by": "reviewer-on-github"}).encode())
            say(f"merge: HTTP {code} {text[:120]}")
            merged = code == 200
        if item["status"] in TERMINAL:
            break
        if item["status"] in WAITING_FOR_PERSON:
            say(f"item waits for a person in {item['status']}: {json.dumps(item.get('open_question') or item.get('summary'))[:300]}")
            break
        time.sleep(5)
    else:
        say("TIMEOUT: the item did not reach a terminal status")

    scenario_checks(item_id, shown)
    report(item_id, shown, started)
    failed = [what for ok, what in CHECKS if not ok]
    print(f"\nSCENARIO {SCENARIO}: {len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed" + ("" if not failed else "; FAILED: " + "; ".join(failed)))
    return 0 if CHECKS and not failed else 1


def report(item_id: str, item: dict, started: float) -> None:
    if item.get("status") in TERMINAL:
        # events are delivered by a sweep a few seconds after the decision: give the last one time to arrive
        for _ in range(30):
            _, text = http("GET", f"{AEGIS}/_aegis/events")
            types = [event.get("type") for event in json.loads(text)]
            if str(item["status"]).lower() in types or item["status"] in ("REJECTED", "CANCELLED"):
                break
            time.sleep(3)
    print("\n==================== REPORT ====================")
    print(f"final status   : {item.get('status')}  (reason={item.get('reason')}, detail={item.get('reason_detail')})")
    print(f"elapsed        : {int(time.time() - started)} s")
    print(f"pull request   : {item.get('pr_url')}  branch={item.get('branch_name')}")
    print(f"reproducible   : {item.get('reproducible')}")
    print("\n-- stage outcomes (step log of the work item) --")
    code, doc = aegis_call("GET", f"/v1/work-items/{item_id}/steps?limit=500")
    steps = doc.get("data") if isinstance(doc.get("data"), list) else []
    models = sum(1 for step in steps if step.get("kind") == "model_call")
    tools = sum(1 for step in steps if step.get("kind") == "tool_call")
    for step in steps:
        if step.get("kind") in ("model_call", "tool_call"):
            continue
        what = step.get("decision") or ""
        print(f"  {str(step.get('at', ''))[11:19]} {str(step.get('stage') or ''):13} {str(step.get('kind')):9} {what[:40]:40} {str(step.get('rationale') or '')[:90]}")
    print(f"  ({len(steps)} step-log entries in all: {models} model calls, {tools} tool calls)")
    if not steps:
        print(f"  (steps answered {code}: {str(doc)[:400]})")
    sha = (item.get("summary") or {}).get("deployed_sha") or ""
    _, state_text = http("GET", f"{GITHUB}/_admin/state")
    state = json.loads(state_text) if state_text.startswith("{") else {}
    deployed = (state.get("deployed") or {}).get(f"{OWNER}/{REPO}", "")
    pulls = (state.get("pulls") or {}).get(f"{OWNER}/{REPO}", [])
    merge_sha = pulls[0]["merge_commit_sha"] if pulls else None
    _, version = http("GET", f"{APP}/version")
    _, after = http("GET", f"{APP}/total?items=3,4,5")
    _, single = http("GET", f"{APP}/total?items=10")
    print("\n-- deployment --")
    print(f"merge commit   : {merge_sha}")
    print(f"mock CD deployed: {deployed}")
    print(f"app /version   : {version.strip()}   match={'YES' if merge_sha and version.strip() == merge_sha else 'NO'}")
    print(f"AFTER: GET /total?items=3,4,5 -> {after.strip()}   GET /total?items=10 -> {single.strip()}")
    print("\n-- events received by fake Aegis (through the gateway) --")
    _, events_text = http("GET", f"{AEGIS}/_aegis/events")
    all_events = json.loads(events_text)
    steps_seen = sum(1 for event in all_events if event.get("type") == "step")
    print(f"  ({steps_seen} progress 'step' events not listed)")
    for event in all_events:
        if event.get("type") == "step":
            continue
        data = event.get("data") or {}
        brief = {k: str(v)[:70] for k, v in data.items() if k in ("reason", "stage", "summary", "pr_url", "head_sha", "round", "cause", "merge_sha")}
        print(f"  {str(event.get('created_at') or event.get('occurred_at') or '')[11:19]} {event.get('type'):18} {brief}")
    _, llm_text = http("GET", f"{AEGIS}/_aegis/llm-log")
    llm = json.loads(llm_text)
    print(f"\n-- model --\n  {len(llm)} calls to the real model (qwen via the local LLM gateway), "
          f"{sum(c.get('input_tokens', 0) for c in llm)} input / {sum(c.get('output_tokens', 0) for c in llm)} output tokens, "
          f"{sum(1 for c in llm if c.get('invalid_output'))} invalid outputs, {sum(1 for c in llm if c.get('attempts', 1) > 1)} needed a repair")
    print("\n-- audit ledger (via the gateway) --")
    entries: list[dict] = []
    cursor = 0
    while True:
        code, doc = aegis_call("GET", f"/v1/incidents/{INCIDENT}/audit-ledger?cursor={cursor}&limit=500")
        data = doc.get("data") or {}
        batch = data.get("entries") or data.get("items") or []
        entries += batch
        cursor = data.get("next_cursor")
        if not cursor or not batch:
            break
    print(f"  {len(entries)} entries (HTTP {code})")
    print("\n-- sub ledger (via the gateway; the full JSON is in e2e/.out/sub-ledger.json) --")
    code, doc = aegis_call("GET", f"/v1/incidents/{INCIDENT}/sub-ledger")
    data = doc.get("data", doc)
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".out", "sub-ledger.json")
        with open(path, "w", encoding="utf8") as handle:
            json.dump(data, handle, indent=2)
    except OSError:
        pass
    inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else {}
    compact = {k: v for k, v in (inner or data).items() if k != "attempts"}
    compact["attempts"] = [
        {"round": a.get("round"), "stage_entries": len(a.get("stages", [])),
         **{k: str(v)[:140] for k, v in a.items() if k not in ("round", "stages")}}
        for a in inner.get("attempts", [])
    ]
    print(json.dumps({"incident_key": data.get("incident_key"), "status": data.get("status"), **compact}, indent=2)[:5000])
    print(f"\n(sub ledger HTTP {code})")


if __name__ == "__main__":
    args = sys.argv[1:]
    if len(args) == 2 and args[0] == "--scenario" and args[1] in SCENARIOS:
        SCENARIO, INCIDENT = args[1], SCENARIOS[args[1]]
    elif args:
        sys.exit(f"usage: driver.py [--scenario {'|'.join(SCENARIOS)}]")
    sys.exit(main())
