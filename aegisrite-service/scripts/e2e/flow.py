# ruff: noqa: T201
"""Shared steps for the live scenarios E1 to E6: who sends, who approves, waiting, evidence.

Endpoints used (checked against `backend/app/api/v1/*.py`, `docs/aegis-v2/API-v2.md`):

- `GET  /api/v1/incidents/{id}/timeline`      events: `seq`, `type`, `occurred_at`, `actor`, `data`
- `GET  /api/v1/incidents/{id}/approvals`     `state` pending | approved | rejected ..., `action_code`
- `GET  /api/v1/incidents/{id}/plans`         one row per Planning round: `plan_kind`, `steps`, `fit_score`
- `GET  /api/v1/incidents/{id}/solution`      the shown Diagnose draft: `cause`, `scope`
- `GET  /api/v1/incidents/{id}/actions`       the action runs and what the product answered
- `GET  /api/v1/incidents/{id}/verification`  latest Verify attempt: `state`, `checks`, `next`
- `POST /api/v1/approvals/{id}:approve|:reject`   `{reason}` (reject also `{instruction}`)
- `GET  /api/v1/fix-records`, `POST /api/v1/fix-records/{id}:approve`

Two people take part, because whoever sent the event can not approve it (403 `SELF_APPROVAL`):
the *sender* (`AEGIS_SENDER_USER` / `AEGIS_SENDER_PASSWORD`, an Operator) sends events, the
Admin (`AEGIS_ADMIN_PASSWORD`) approves. Without the sender variables the Admin sends too, and
the approval step then fails with SELF_APPROVAL: the scenario says so.

A rejection with an instruction (E2) needs a third person: whoever gives the instruction asked for
the new plan, so they can not approve it either (the same rule). The *reviewer*
(`AEGIS_REVIEWER_USER` / `AEGIS_REVIEWER_PASSWORD`, an Operator) gives it; the Admin approves.
"""

import json
import os
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from client import AegisClient, ApiError

TESTKIT_URL = os.environ.get("AEGIS_TESTKIT_URL", "http://localhost:8099")
STATE_FILE = Path(os.environ.get("AEGIS_E2E_STATE", Path(tempfile.gettempdir()) / "aegis-e2e.json"))
APPROVAL_REASON = "Aegis v2 end-to-end validation: the plan matches the evidence"


class Report:
    """Numbered steps with timings, collected problems and one `RESULT:` line at the end."""

    def __init__(self, scenario: str, title: str) -> None:
        self.scenario = scenario
        self.started = time.time()
        self.problems: list[str] = []
        self.timings: dict[str, float] = {}
        self.facts: dict[str, Any] = {}
        self._n = 0
        self._mark = self.started
        print(f"=== SCENARIO {scenario}: {title} ===")

    def step(self, text: str) -> None:
        """Start a numbered step."""
        self._n += 1
        print(f"STEP {self._n}: {text}")

    def timed(self, name: str) -> None:
        """Record the seconds since the previous `timed` call (or the start) under `name`."""
        now = time.time()
        self.timings[name] = round(now - self._mark, 1)
        self._mark = now
        print(f"  [timing] {name}: {self.timings[name]} s")

    def check(self, ok: bool, text: str) -> bool:
        """Record a check; a failed one is a problem."""
        print(f"  {'ok  ' if ok else 'FAIL'} {text}")
        if not ok:
            self.problems.append(text)
        return ok

    def fact(self, key: str, value: Any) -> None:
        """Keep a value for the evidence file."""
        self.facts[key] = value

    def finish(self) -> str:
        """Print the result line and return PASS or FAIL."""
        total = round(time.time() - self.started, 1)
        print(f"  [timing] total: {total} s")
        self.timings["total"] = total
        remember(self.scenario, {**self.facts, "timings": self.timings, "problems": self.problems})
        if self.problems:
            for p in self.problems:
                print(f"  PROBLEM: {p}")
            print("RESULT: FAIL")
            return "FAIL"
        print("RESULT: PASS")
        return "PASS"


def remember(scenario: str, data: dict[str, Any]) -> None:
    """Keep what a scenario did (incident ids, timings) in the state file; E6 reads it."""
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state[scenario] = data
    STATE_FILE.write_text(json.dumps(state, indent=2, default=str), encoding="utf-8")


def recall() -> dict[str, Any]:
    """What earlier scenarios kept."""
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# --- people -----------------------------------------------------------------------------


def sign_in() -> tuple[AegisClient, AegisClient]:
    """(admin, sender): the sender is a second person when AEGIS_SENDER_* are set."""
    admin = AegisClient()
    print(f"  signed in as {admin.login().get('email')} (approves)")
    password = os.environ.get("AEGIS_SENDER_PASSWORD")
    email = os.environ.get("AEGIS_SENDER_USER")
    if not password or not email:
        print("  AEGIS_SENDER_USER / AEGIS_SENDER_PASSWORD not set: the Admin sends events too,")
        print("  so approving will be refused (SELF_APPROVAL)")
        return admin, admin
    sender = AegisClient(email=email, password=password)
    print(f"  signed in as {sender.login().get('email')} (sends events)")
    return admin, sender


def sign_in_reviewer() -> AegisClient:
    """The third person, who rejects with an instruction (E2); fails loudly when not set."""
    email = os.environ.get("AEGIS_REVIEWER_USER")
    password = os.environ.get("AEGIS_REVIEWER_PASSWORD")
    if not email or not password:
        raise SystemExit(
            "Error: E2 needs a third person: set AEGIS_REVIEWER_USER and AEGIS_REVIEWER_PASSWORD "
            "(an Operator; whoever gives the instruction can not approve the new plan)."
        )
    reviewer = AegisClient(email=email, password=password)
    print(f"  signed in as {reviewer.login().get('email')} (rejects with an instruction)")
    return reviewer


# --- the test kit -----------------------------------------------------------------------


def testkit_mode() -> str:
    """The test kit's current mode (`normal`, `no_effect`, `fail`)."""
    return str(httpx.get(f"{TESTKIT_URL}/testkit/mode", timeout=10).json()["mode"])


def set_testkit_mode(mode: str) -> None:
    """Change the mode of new executions; the token is only needed when one is set."""
    headers = {}
    token = os.environ.get("TESTKIT_ADMIN_TOKEN")
    if token:
        headers["X-Testkit-Token"] = token
    resp = httpx.post(
        f"{TESTKIT_URL}/testkit/mode", json={"mode": mode}, headers=headers, timeout=10
    )
    resp.raise_for_status()


# --- incidents --------------------------------------------------------------------------


def timeline(client: AegisClient, incident_id: str) -> list[dict[str, Any]]:
    """The incident's events, oldest first."""
    return list(client.get_data(f"/api/v1/incidents/{incident_id}/timeline"))


def event_types(client: AegisClient, incident_id: str) -> list[str]:
    """Just the event types of the timeline."""
    return [str(e["type"]) for e in timeline(client, incident_id)]


def wait_until(
    client: AegisClient,
    incident_id: str,
    what: str,
    test: Callable[[AegisClient, str], Any],
    timeout_s: int = 600,
    every_s: int = 5,
) -> Any:
    """Poll `test(client, incident_id)` until it returns something truthy (returned)."""
    start = time.time()
    last = ""
    while time.time() - start < timeout_s:
        found = test(client, incident_id)
        if found:
            print(f"  {what}: after {time.time() - start:.0f} s")
            return found
        status = client.get_incident(incident_id).get("status")
        if status != last:
            print(f"  ... {what}: incident is {status} ({time.time() - start:.0f} s)")
            last = str(status)
        time.sleep(every_s)
    raise TimeoutError(f"{what}: not within {timeout_s} s (incident {incident_id})")


def pending_approval(client: AegisClient, incident_id: str) -> dict[str, Any] | None:
    """The incident's approval waiting for a decision, if there is one."""
    rows = client.get_data(f"/api/v1/incidents/{incident_id}/approvals")
    waiting = [r for r in rows if r.get("state") == "pending"]
    return dict(waiting[-1]) if waiting else None


def wait_for_approval(
    client: AegisClient, incident_id: str, timeout_s: int = 600
) -> dict[str, Any]:
    """Wait for a pending approval (Diagnose and Planning each take a model call)."""
    return dict(wait_until(client, incident_id, "pending approval", pending_approval, timeout_s))


def wait_for_status(
    client: AegisClient, incident_id: str, statuses: set[str], timeout_s: int = 600
) -> dict[str, Any]:
    """Wait until the incident's status is one of `statuses`."""

    def test(c: AegisClient, i: str) -> dict[str, Any] | None:
        incident = c.get_incident(i)
        return incident if incident.get("status") in statuses else None

    return dict(wait_until(client, incident_id, f"status {sorted(statuses)}", test, timeout_s))


def wait_for_event(
    client: AegisClient, incident_id: str, event_type: str, count: int = 1, timeout_s: int = 600
) -> list[dict[str, Any]]:
    """Wait until the timeline holds `count` events of a type."""

    def test(c: AegisClient, i: str) -> list[dict[str, Any]] | None:
        rows = [e for e in timeline(c, i) if e["type"] == event_type]
        return rows if len(rows) >= count else None

    return list(wait_until(client, incident_id, f"event {event_type} x{count}", test, timeout_s))


def decide(
    admin: AegisClient,
    approval: dict[str, Any],
    approve: bool,
    reason: str,
    instruction: str | None = None,
) -> dict[str, Any]:
    """Approve or reject as the Admin: 200 settled, 202 still being recorded."""
    path = f"/api/v1/approvals/{approval['id']}:{'approve' if approve else 'reject'}"
    body: dict[str, Any] = {"reason": reason}
    if instruction:
        body["instruction"] = instruction
    return dict(admin.post_data(path, body, ok=(200, 202)))


def plan_codes(item: dict[str, Any]) -> list[str]:
    """The action codes of an approval's plan or of a Planning round's steps."""
    steps = item.get("plan") or item.get("steps") or []
    codes = [str(s.get("code")) for s in steps if isinstance(s, dict)]
    if not codes and item.get("action_code"):
        codes = [str(item["action_code"])]
    return codes


def plan_rounds(client: AegisClient, incident_id: str) -> list[dict[str, Any]]:
    """Every Planning round, oldest first."""
    return list(client.get_data(f"/api/v1/incidents/{incident_id}/plans"))


def verification(client: AegisClient, incident_id: str) -> dict[str, Any] | None:
    """The latest Verify attempt, or None while Verify never ran (404 VERIFICATION_NOT_FOUND)."""
    try:
        return dict(client.get_data(f"/api/v1/incidents/{incident_id}/verification"))
    except ApiError as exc:
        if exc.code == "VERIFICATION_NOT_FOUND":
            return None
        raise


def fix_record(client: AegisClient, incident_id: str) -> dict[str, Any] | None:
    """The incident's fix record, if one is drafted."""
    rows = client.get_data("/api/v1/fix-records", limit=200)
    mine = [r for r in rows if str(r.get("incident_id")) == incident_id]
    return dict(mine[0]) if mine else None


def deliveries(client: AegisClient, incident_id: str, kind: str) -> list[dict[str, Any]]:
    """What the Teams and Email boxes were sent about an incident, of one kind (Admin only)."""
    rows = client.get_data("/api/v1/notifications/deliveries", limit=200)
    return [r for r in rows if str(r.get("incident_id")) == incident_id and r.get("kind") == kind]


def check_notification(
    rep: Report, client: AegisClient, incident_id: str, kind: str, label: str
) -> None:
    """A notification of `kind` was recorded for the incident, when the System Map has a Teams or
    Email box to send to. Without a box nothing is sent (API-v2.md, "Notifications"): the check is
    skipped and the evidence says so, it is not a pass."""
    saved = client.get_data(f"/api/v1/maps/{client.product}/{client.environment}")
    boxes = [c["type"] for c in saved["components"] if c["type"] in ("teams", "email")]
    if not boxes:
        print(f"  {label}: not checked, the System Map has no Teams or Email box")
        rep.fact(f"{kind}_notification", "not checked: no Teams or Email box on the map")
        return
    # The poller reads the timeline every 15 s: give it a few polls before saying nothing came.
    deadline = time.time() + 45
    sent = deliveries(client, incident_id, kind)
    while not sent and time.time() < deadline:
        time.sleep(5)
        sent = deliveries(client, incident_id, kind)
    print(f"  {kind} notifications: {[(d['channel'], d['status']) for d in sent]}")
    rep.check(len(sent) >= 1, f"a {kind} notification was recorded")
    rep.fact(f"{kind}_notification", [(d["channel"], d["status"]) for d in sent])


def close_leftovers(admin: AegisClient, rule_id: str, entity: str) -> None:
    """Close an incident an earlier run left open on the same rule and entity: a new event for it
    would only join that incident instead of opening one."""
    for row in admin.list_incidents(
        product=admin.product,
        environment=admin.environment,
        scope="environment",
        state="all",
        rule_id=rule_id,
    ):
        if row.get("entity") != entity or row["status"] in ("RESOLVED", "CLOSED"):
            continue
        print(f"  closing an earlier run's incident {row['incident_key']} ({row['status']})")
        admin.post_data(
            f"/api/v1/incidents/{row['id']}:close",
            {"reason": "Aegis v2 end-to-end validation: clear the way for a new run"},
            ok=(200, 202),
        )
        deadline = time.time() + 60
        while time.time() < deadline:
            if admin.get_incident(row["id"])["status"] in ("RESOLVED", "CLOSED"):
                break
            time.sleep(2)
