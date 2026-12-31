"""Round 3 driver: the REAL Aegis backend (repo aegisrite-service, feature/sdlc-v5) in the e2e stack.

Needs Python with httpx (the Aegis venv has it). Phases (python real_aegis.py PHASE):
  seed      people, product, environment, models, agent links, all through Aegis's own API
  incident  send a detection event as the sender; wait until Planning says "code change needed" (AWAITING_CODE_FIX)
  fix       approve it as the Admin (a second person), follow the work item, merge the PR as the reviewer, wait for RESOLVED
  watch     check the Oversight watch (SDLC_WATCH_SECONDS / _CHECK_SECONDS) closes the incident, the KB write, the closure POST
  report    what Aegis recorded (timeline, work item, agent runs) and the SDLC sub ledger
  all       seed, incident, fix, watch, report
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx

AEGIS = f"http://127.0.0.1:{os.environ.get('PORT_AEGIS_REAL', '18100')}"
GITHUB = f"http://127.0.0.1:{os.environ.get('PORT_GITHUB', '19100')}"
APP = f"http://127.0.0.1:{os.environ.get('PORT_APP', '18200')}"
SDLC = f"http://127.0.0.1:{os.environ.get('PORT_SDLC', '18000')}"
OWNER, REPO = os.environ.get("DEMO_REPO", "acme/shop-totals").split("/")
PRODUCT, ENVIRONMENT = "SHOPTOTALS", "DEMO"
ADMIN = ("admin@aegis.local", "E2e-admin-password-2!")
ADMIN_INITIAL = "E2e-admin-password-1!"  # ADMIN_INITIAL_PASSWORD of .env.aegis; the Admin must choose another at first sign-in
SENDER = ("ops.sender@aegis.local", "E2e-sender-password-1!")
LLM_BASE = os.environ.get("E2E_LLM_BASE", "http://llm-gateway:4000/v1")
LLM_BASE_ALT = os.environ.get("E2E_LLM_BASE_ALT", "http://ritesync-local-llm-gateway-1:4000/v1")
LLM_MODEL = os.environ.get("E2E_LLM_MODEL", "qwen3.6")
STATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".out", "real-aegis-state.json")
CHECKS: list[tuple[bool, str]] = []


def say(message: str) -> None:
    print(f"{datetime.now().strftime('%H:%M:%S')} {message}", flush=True)


def check(ok: bool, what: str) -> bool:
    CHECKS.append((ok, what))
    say(f"CHECK {'PASS' if ok else 'FAIL'}: {what}")
    return ok


class Client:
    def __init__(self, email: str, password: str) -> None:
        self.email, self.password = email, password
        self.http = httpx.Client(base_url=AEGIS, timeout=120.0, limits=httpx.Limits(keepalive_expiry=1.0))
        self.csrf = ""

    def login(self) -> None:
        r = self.http.post("/api/v1/auth/login", json={"email": self.email, "password": self.password})
        data = (r.json().get("data") or {}) if r.status_code == 200 else {}
        if self.email == ADMIN[0] and r.status_code != 200:
            r = self.http.post("/api/v1/auth/login", json={"email": self.email, "password": ADMIN_INITIAL})
            data = (r.json().get("data") or {}) if r.status_code == 200 else {}
        if data.get("change_password_token"):  # the seeded Admin chooses a password at first sign-in
            r = self.http.post("/api/v1/auth/password-link", json={"token": data["change_password_token"], "new_password": self.password})
            assert r.status_code == 200, r.text
            r = self.http.post("/api/v1/auth/login", json={"email": self.email, "password": self.password})
            data = r.json().get("data") or {}
        assert r.status_code == 200 and data.get("session"), f"login {self.email}: {r.status_code} {r.text[:200]}"
        self.csrf = data["session"]["csrf_token"]
        for cookie in list(self.http.cookies.jar):  # the cookie is Secure; the jar would not send it over plain http
            self.http.cookies.set(cookie.name, cookie.value or "")

    def call(self, method: str, path: str, body: Any = None, ok: tuple[int, ...] = (200, 201, 202)) -> Any:
        headers = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.http.request(method, path, json=body, headers=headers)
        try:
            doc = r.json()
        except ValueError:
            doc = {"raw": r.text}
        if r.status_code not in ok:
            raise RuntimeError(f"{method} {path} -> {r.status_code} {json.dumps(doc)[:400]}")
        return doc.get("data") if isinstance(doc, dict) and "data" in doc else doc

    def try_call(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        headers = {"X-CSRF-Token": self.csrf} if method != "GET" else {}
        r = self.http.request(method, path, json=body, headers=headers)
        try:
            return r.status_code, r.json()
        except ValueError:
            return r.status_code, {"raw": r.text}


def save(key: str, value: Any) -> None:
    state = load()
    state[key] = value
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf8") as handle:
        json.dump(state, handle, indent=2)


def load() -> dict:
    try:
        with open(STATE, encoding="utf8") as handle:
            return json.load(handle)
    except OSError:
        return {}


def _status(url: str) -> int:
    try:
        return httpx.get(url, timeout=3).status_code
    except httpx.HTTPError:
        return 0


def wait_ready() -> None:
    for what, url in (("aegis", f"{AEGIS}/health"), ("sdlc api", f"{SDLC}/readyz"), ("github", f"{GITHUB}/healthz"), ("demo app", f"{APP}/version")):
        end = time.time() + 180
        while _status(url) != 200:
            if time.time() > end:
                sys.exit(f"NOT READY: {what}")
            time.sleep(2)
        say(f"ready: {what}")


# ---- seed -------------------------------------------------------------------------------------------------------------


def seed() -> None:
    say("== seed through Aegis's API ==")
    admin = Client(*ADMIN)
    admin.login()
    existing = {p["email"] for p in admin.call("GET", "/api/v1/people")}
    if SENDER[0] not in existing:
        added = admin.call("POST", "/api/v1/people", {"email": SENDER[0], "name": "Ops Sender", "roles": ["Operator"], "reason": "e2e: the person who raises the demo incident"})
        link = added.get("link") or {}
        token = link.get("token") or str(link.get("url", "")).rsplit("/", 1)[-1]
        r = httpx.post(f"{AEGIS}/api/v1/auth/password-link", json={"token": token, "new_password": SENDER[1]}, timeout=30)
        assert r.status_code == 200, f"sender password: {r.status_code} {r.text[:300]}"
        say(f"person added: {SENDER[0]} (Operator)")
    products = {p["key"] for p in admin.call("GET", "/api/v1/products")}
    if PRODUCT not in products:
        admin.call("POST", "/api/v1/products", {"key": PRODUCT, "name": "Shop Totals (e2e demo app)", "reason": "e2e demo application"})
        admin.call("POST", f"/api/v1/products/{PRODUCT}/environments", {"key": ENVIRONMENT, "reason": "e2e demo environment"})
        say(f"product {PRODUCT} / {ENVIRONMENT} registered")
    models = {m["name"]: m for m in admin.call("GET", "/api/v1/ai-models")}
    spec = {"timeout_seconds": 50, "answer_timeout_seconds": 55, "max_input_chars": 200000, "kind": "vLLM", "model": LLM_MODEL}
    for name, base, fit in (("qwen3.6 (local gateway)", LLM_BASE, True), ("qwen3.6 (local gateway, reviewer seat)", LLM_BASE_ALT, False)):
        if name in models:
            continue
        saved = admin.call("POST", "/api/v1/ai-models", {**spec, "name": name, "base_url": base, "fit_for_coding": fit, "reason": "e2e: the local Qwen model"})
        say(f"model {name}: test ok={saved['test']['ok']} {saved['test']['detail'][:80]!r} {saved['test']['latency_ms']} ms")
        models[name] = saved["model"]
    main_id, alt_id = models["qwen3.6 (local gateway)"]["id"], models["qwen3.6 (local gateway, reviewer seat)"]["id"]
    for agent in ("diagnose", "planning", "verify", "oversight", "assistant", "detect", "audit", "sdlc_planner", "sdlc_pre_qa", "sdlc_coder", "sdlc_post_qa"):
        code, doc = admin.try_call("POST", f"/api/v1/agents/{agent}:set-model", {"model_id": main_id, "reason": "e2e: link the local model"})
        say(f"agent {agent} -> main model: {code} {'' if code == 200 else json.dumps(doc)[:160]}")
    code, doc = admin.try_call("POST", "/api/v1/agents/sdlc_reviewer:set-model", {"model_id": alt_id, "reason": "e2e: a different model entry for the reviewer"})
    say(f"agent sdlc_reviewer -> reviewer seat: {code} {'' if code == 200 else json.dumps(doc)[:160]}")
    save("models", {"main": main_id, "reviewer": alt_id})


# ---- incident ---------------------------------------------------------------------------------------------------------

LINES = [
    "GET /total?items=3,4,5 -> 200 {\"items\": [3, 4, 5], \"total\": 7}  (customer and support expected 12)",
    "GET /total?items=10 -> 200 {\"items\": [10], \"total\": 0}",
    "GET /total?items=1,1 -> 200 {\"items\": [1, 1], \"total\": 1}",
    "ticket CS-4471: \"my basket of 3 items is charged as if it had 2\"",
    "app.total_mismatch: computed total is below the sum of the item prices; the last item is never added",
]


def incident() -> dict:
    say("== the incident ==")
    sender = Client(*SENDER)
    sender.login()
    now = datetime.now(UTC)
    event = {
        "event_id": f"e2e-r3-{uuid.uuid4().hex[:8]}", "rule_id": "U01", "product": PRODUCT, "environment": ENVIRONMENT,
        "entity": "shop-totals.total",
        "summary": "Cart total is too low: the last item is not counted (GET /total drops the last price)",
        "evidence": [{"time": now.isoformat(), "line": line, "level": "error", "component": "shop-totals"} for line in LINES],
    }
    sent = sender.call("POST", "/api/v1/incidents/events", event)
    say(f"event sent: {sent}")
    admin = Client(*ADMIN)
    admin.login()
    end = time.time() + 180
    found = None
    while time.time() < end and not found:
        rows = admin.call("GET", f"/api/v1/incidents?product={PRODUCT}&environment={ENVIRONMENT}&scope=environment&state=all&limit=50")
        mine = [r for r in rows if r.get("entity") == event["entity"]]
        found = max(mine, key=lambda r: str(r["created_at"])) if mine else None
        time.sleep(3)
    assert found, "no incident was created"
    iid = found["id"]
    say(f"incident {found.get('incident_key')} ({iid}) status {found['status']}")
    save("incident", {"id": iid, "key": found.get("incident_key")})
    last = ""
    end = time.time() + 900
    inc = found
    while time.time() < end:
        inc = admin.call("GET", f"/api/v1/incidents/{iid}")
        if inc["status"] != last:
            say(f"incident status: {inc['status']}")
            last = inc["status"]
        if inc["status"] in ("AWAITING_CODE_FIX", "AWAITING_APPROVAL", "CLOSED", "RESOLVED", "ESCALATED", "HELD"):
            break
        time.sleep(5)
    plans = admin.call("GET", f"/api/v1/incidents/{iid}/plans")
    say("plans: " + json.dumps([{k: (str(v)[:200]) for k, v in p.items() if k in ("plan_kind", "code_change", "steps")} for p in plans])[:900])
    types = [e["type"] for e in admin.call("GET", f"/api/v1/incidents/{iid}/timeline")]
    say(f"timeline: {types}")
    return inc


# ---- through the real Aegis client (its own signed calls to the gateway) -----------------------------------------------

AEGIS_CONTAINER = os.environ.get("E2E_AEGIS_CONTAINER", "sdlc-e2e-aegis-backend-1")


def sdlc_get(path: str) -> Any:
    """GET on the SDLC side through the gateway, signed by the real Aegis client (app.sdlc.client) inside the backend container."""
    import subprocess

    code = (
        "import asyncio, json\n"
        "from app.sdlc.client import SdlcClient\n"
        "async def main():\n"
        f"    r = await SdlcClient.from_settings().get({path!r})\n"
        "    print(json.dumps(r.data))\n"
        "asyncio.run(main())\n"
    )
    out = subprocess.run(["docker", "exec", "-i", AEGIS_CONTAINER, "python", "-"], input=code, capture_output=True, text=True, timeout=60)
    if out.returncode != 0:
        return {"error": out.stderr[-400:]}
    return json.loads(out.stdout.strip().splitlines()[-1])


def kb_probe() -> dict:
    """The SDLC service's own KB client (e2e/kb_probe.py, run in its worker container), against the real Aegis through the gateway."""
    import subprocess

    probe = os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb_probe.py")
    worker = os.environ.get("E2E_SDLC_WORKER_CONTAINER", "sdlc-e2e-sdlc-worker-1")
    subprocess.run(["docker", "cp", probe, f"{worker}:/tmp/kb_probe.py"], check=True, capture_output=True)
    out = subprocess.run(["docker", "exec", worker, "python", "/tmp/kb_probe.py", "acme/shop-totals", "SHOPTOTALS"], capture_output=True, text=True, timeout=120)
    try:
        return json.loads(out.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"error": (out.stderr or out.stdout)[-400:]}


def timeline(admin: Client, iid: str) -> list[dict]:
    return admin.call("GET", f"/api/v1/incidents/{iid}/timeline")


def wait_types(admin: Client, iid: str, wanted: set[str], seconds: int) -> list[str]:
    end = time.time() + seconds
    while True:
        types = [e["type"] for e in timeline(admin, iid)]
        if wanted <= set(types) or time.time() > end:
            return types
        time.sleep(5)


def _merge(number: int) -> tuple[int, str]:
    r = httpx.post(f"{GITHUB}/_admin/merge", json={"owner": OWNER, "repo": REPO, "number": number, "by": "reviewer-on-github"}, timeout=30)
    return r.status_code, r.text


def fix() -> None:
    say("== the code fix ==")
    state = load()
    iid = state["incident"]["id"]
    admin = Client(*ADMIN)
    admin.login()
    inc = admin.call("GET", f"/api/v1/incidents/{iid}")
    say(f"incident {inc['incident_key']} is {inc['status']}")
    check(inc["status"] == "AWAITING_CODE_FIX", "incident waits for a code fix")
    code, doc = admin.try_call("POST", f"/api/v1/incidents/{iid}/code-fix:approve", {"reason": "e2e: the change matches the evidence (second person, not the sender)"})
    say(f"approve: HTTP {code} status={(doc.get('data') or {}).get('status')} err={doc.get('error')}")
    check(code == 202, f"approval accepted (HTTP {code})")
    started = time.time()
    last, merged, item = "", False, {}
    while time.time() - started < 45 * 60:
        item = admin.call("GET", f"/api/v1/incidents/{iid}/code")
        marker = f"{item['status']} round {item['round']}"
        if marker != last:
            say(f"work item: {marker} pr={item.get('pr_number')} err={item.get('last_error')} end={item.get('end_reason')}")
            last = marker
        if item["status"] == "DONE" and item.get("pr_number") and not merged:
            code2, text = _merge(item["pr_number"])
            say(f"the reviewer merges PR #{item['pr_number']} on GitHub: HTTP {code2} {text[:100]}")
            merged = code2 == 200
        if item["status"] in {"REJECTED", "NOT_REPRODUCIBLE", "RESOLVED", "CLOSED", "FAILED", "CANCELLED", "ENVIRONMENT_ISSUE", "NEEDS_INFO", "SUBMIT_FAILED"}:
            break
        time.sleep(5)
    save("fix", {"status": item.get("status"), "seconds": int(time.time() - started), "work_item_id": item.get("work_item_id"), "pr_url": item.get("pr_url")})
    check(item.get("status") == "RESOLVED", f"work item RESOLVED on the Aegis side (got {item.get('status')})")


def watch() -> None:
    say("== Oversight's watch ==")
    state = load()
    iid, key = state["incident"]["id"], state["incident"]["key"]
    admin = Client(*ADMIN)
    admin.login()
    types = wait_types(admin, iid, {"OVERSIGHT_WATCH_STARTED"}, 120)
    check("OVERSIGHT_WATCH_STARTED" in types, "OVERSIGHT_WATCH_STARTED is on the timeline after resolved")
    item = admin.call("GET", f"/api/v1/incidents/{iid}/code")
    say(f"watch on the Code tab: {json.dumps(item.get('watch'))[:400]}")
    watch_seconds = int(os.environ.get("SDLC_WATCH_SECONDS", "120"))
    types = wait_types(admin, iid, {"OVERSIGHT_WATCH_CLOSED"}, watch_seconds + 240)
    check("OVERSIGHT_WATCH_CLOSED" in types, "OVERSIGHT_WATCH_CLOSED after the watch time")
    inc = admin.call("GET", f"/api/v1/incidents/{iid}")
    say(f"incident status after the watch: {inc['status']}")
    check(inc["status"] in ("RESOLVED", "CLOSED"), f"incident is closed/resolved on Aegis (got {inc['status']})")
    # the KB write and the ledger POST are retried by Temporal: give them time
    end = time.time() + 240
    while time.time() < end:
        item = admin.call("GET", f"/api/v1/incidents/{iid}/code")
        w = item.get("watch") or {}
        if w.get("kb_written_at") and w.get("ledger_notified_at"):
            break
        time.sleep(5)
    say(f"watch row: {json.dumps(item.get('watch'))[:700]}")
    ledger = sdlc_get(f"/v1/incidents/{iid}/sub-ledger")  # the service keys it by the incident_id Aegis submitted (the UUID)
    status = (ledger or {}).get("status") if isinstance(ledger, dict) else None
    say(f"SDLC sub ledger status: {status}  closure={json.dumps(((ledger or {}).get('data') or {}).get('closure'))[:300]}")
    check(status == "closed", f"SDLC sub ledger shows closed (got {status})")
    w = item.get("watch") or {}
    check(bool(w.get("knowledge_written")), "the watch wrote the fix to the knowledge base")
    check(bool(w.get("ledger_notified")), "the watch told the SDLC ledger (closure POST accepted)")


def report() -> None:
    say("== what Aegis recorded ==")
    state = load()
    iid, key = state["incident"]["id"], state["incident"]["key"]
    admin = Client(*ADMIN)
    admin.login()
    print("-- incident timeline --")
    for e in timeline(admin, iid):
        brief = json.dumps(e.get("data"))[:110] if e.get("data") else ""
        print(f"  {str(e.get('occurred_at'))[11:19]} {e['type']:30} {e.get('actor') or ''}  {brief}")
    item = admin.call("GET", f"/api/v1/incidents/{iid}/code")
    print("-- work item (Code tab) --")
    print(json.dumps({k: item.get(k) for k in ("work_item_id", "status", "round", "pr_url", "pr_number", "repository", "attempts", "watch")}, indent=1)[:1800])
    print("-- agent runs of the SDLC agents (model calls Aegis served) --")
    total = 0
    for agent in ("sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa"):
        runs = admin.call("GET", f"/api/v1/agents/{agent}/runs?limit=200")
        total += len(runs)
        outcomes: dict[str, int] = {}
        for r in runs:
            name = str(r.get("outcome") or r.get("status"))
            outcomes[name] = outcomes.get(name, 0) + 1
        print(f"  {agent:14} {len(runs):3} runs {outcomes}")
    print(f"  total {total}")
    ledger = sdlc_get(f"/v1/incidents/{iid}/sub-ledger")
    print("-- SDLC sub ledger (through the gateway, signed by the real Aegis client) --")
    print(json.dumps({k: v for k, v in (ledger or {}).items() if k != "data"}, indent=1)[:600])
    print("closure:", json.dumps(((ledger or {}).get("data") or {}).get("closure")))
    types = [e["type"] for e in timeline(admin, iid)]
    want = ["CODE_CHANGE_NEEDED", "CODE_FIX_APPROVED", "CODE_FIX_SUBMITTED", "CODE_FIX_ACCEPTED", "CODE_FIX_PR_OPENED", "CODE_FIX_READY",
            "CODE_FIX_MERGED", "CODE_FIX_DEPLOYED", "CODE_FIX_RESOLVED", "OVERSIGHT_WATCH_STARTED", "OVERSIGHT_WATCH_CLOSED", "RESOLVED"]
    check(all(t in types for t in want), "timeline has " + ", ".join(t for t in want if t in types) + (" (missing: " + ", ".join(t for t in want if t not in types) + ")" if not all(t in types for t in want) else ""))
    check(total >= 10, f"Aegis's gateway served {total} model calls for the SDLC agents")
    kb = kb_probe()
    print("-- knowledge-base search as the SDLC service makes it (through the gateway) --")
    print(json.dumps(kb))
    check(isinstance((kb.get("acme/shop-totals") or {}).get("hits"), int) and (kb["acme/shop-totals"]["hits"] >= 1), "KB search by repository name answers with hits")


if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "all"
    wait_ready()
    if phase in ("seed", "all"):
        seed()
    if phase in ("incident", "all"):
        incident()
    if phase in ("fix", "all"):
        fix()
    if phase in ("watch", "all"):
        watch()
    if phase in ("report", "all"):
        report()
    if CHECKS:
        failed = [w for ok, w in CHECKS if not ok]
        print(f"\n{len(CHECKS) - len(failed)}/{len(CHECKS)} checks passed" + ("" if not failed else "; FAILED: " + "; ".join(failed)))
        sys.exit(1 if failed else 0)
