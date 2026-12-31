# ruff: noqa: T201
"""Playwright walkthrough of the Aegis console: signs in, visits the main pages, saves screenshots.

Needs `pip install playwright` and `playwright install chromium`. The console URL is the one the
stack serves (FRONTEND_PORT in .env, 8090 by default). The console uses hash routes
(aegisrite-web src/App.tsx, HashRouter): /#/agents, /#/action, /#/action/approvals,
/#/incident/:id, /#/audit, /#/health. A path without the `#/` silently shows the dashboard.

Pages visited (aegisrite-web `aegis-v2`): Agents (seven agents), the incidents of E1 to E4 (read from
the state file the scenarios keep, see flow.py: Diagnosis, Planning, Verify panel and the Oversight
line), Incidents & Approvals, Catalog > Fix records, Oversight, Audit (ledger and "Interval
reviews"), System health and Ask Aegis (a real question, answered by the model).

Checks made: the Agents page names all seven agents; the incident pages show the panels the
scenario should have produced; the Oversight, Fix records and Interval reviews pages show their
content; Ask Aegis answers; the pages raise no uncaught page errors. The exit code is 1 when one
of those fails. Look at every screenshot too: a text check does not see a broken layout.
"""

import argparse
import os
import sys
from pathlib import Path

from flow import recall
from playwright.sync_api import Page, sync_playwright

AGENT_NAMES = [
    "Detect agent",
    "Diagnose agent",
    "Planning agent",
    "Verify agent",
    "Oversight agent",
    "Audit agent",
    "Assistant agent",
]


QUESTION = "How many incidents are open right now, and is anything waiting for approval?"
ENVIRONMENT = os.environ.get("AEGIS_ENVIRONMENT", "LOCAL_STACK")

# (scenario, screenshot name, texts the incident page must show)
INCIDENT_PAGES = [
    ("E1", "03_incident_e1_resolved", ["Diagnosis", "Planning", "Verify", "stayed quiet", "Oversight"]),
    ("E2", "03b_incident_e2_replan", ["Diagnosis", "Planning", "Instruction", "Verify"]),
    ("E3", "03c_incident_e3_verify_failed", ["Planning", "Verify"]),
    ("E4", "03d_incident_e4_code_change", ["Diagnosis", "Planning", "code change"]),
]


def settle(page: Page) -> None:
    """Wait for the page to go quiet; the console polls, so do not insist."""
    try:
        page.wait_for_load_state("networkidle", timeout=8000)
    except Exception:  # a polling page may never go idle
        page.wait_for_timeout(1500)
    page.wait_for_timeout(500)


def visit(page: Page, base: str, route: str, problems: list[str]) -> None:
    """Open a hash route and check the console really is on it (not redirected to the dashboard)."""
    page.goto(f"{base}/#{route}", wait_until="domcontentloaded")
    settle(page)
    wanted = route.split("?")[0]
    if wanted not in page.url:
        problems.append(f"asked for {route} but the console is at {page.url}")


def capture_walkthrough(
    console_url: str, output_dir: str, email: str | None, password: str | None
) -> int:
    """Run the walkthrough; returns the number of problems found."""
    out = Path(output_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    login_email = email or os.environ.get("AEGIS_ADMIN_USER", "admin@aegis.local")
    login_password = password or os.environ.get("AEGIS_ADMIN_PASSWORD")
    if not login_password:
        sys.exit("Error: AEGIS_ADMIN_PASSWORD is required to sign in to the console.")
    base = console_url.rstrip("/")
    problems: list[str] = []
    page_errors: list[str] = []

    print(f"Console: {base}\nScreenshots: {out}")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        print("0. Sign-in screen")
        page.goto(base, wait_until="domcontentloaded")
        page.wait_for_selector('input[type="email"]', timeout=15000)
        page.screenshot(path=str(out / "00_sign_in.png"))
        page.fill('input[type="email"]', login_email)
        page.fill('input[type="password"]', login_password)
        page.click('form button[type="submit"]')
        page.wait_for_selector("aside.rail", timeout=20000)
        settle(page)

        print(f"Choose the environment {ENVIRONMENT} (the console opens on another)")
        visit(page, base, "/dashboard", problems)
        card = page.locator(".card, .env, article, section", has_text=ENVIRONMENT).first
        try:
            card.get_by_text(ENVIRONMENT, exact=True).first.click(timeout=5000)
            page.wait_for_timeout(1500)
        except Exception:
            problems.append(f"could not choose the environment {ENVIRONMENT} on the dashboard")

        print("1. Agents page")
        visit(page, base, "/agents", problems)
        text = page.inner_text("body")
        missing = [n for n in AGENT_NAMES if n not in text]
        print(f"   agents named on the page: {len(AGENT_NAMES) - len(missing)} of 7")
        if missing:
            problems.append(f"Agents page does not name: {missing}")
        page.screenshot(path=str(out / "01_agents_page.png"), full_page=True)

        print("2. Incidents (all states)")
        visit(page, base, "/action?state=all&scope=all", problems)
        page.screenshot(path=str(out / "02_incidents_list.png"))

        print("3. The incidents of E1 to E4: Diagnosis, Planning, Verify and the Oversight line")
        state = recall()
        for scenario, shot, wanted in INCIDENT_PAGES:
            entry = state.get(scenario)
            incident_id = entry.get("incident_id") if isinstance(entry, dict) else None
            if not incident_id:
                problems.append(f"{scenario}: no incident id in the state file (run the scenario)")
                continue
            visit(page, base, f"/incident/{incident_id}", problems)
            page.wait_for_timeout(4000)  # the panels load their own data
            text = page.inner_text("body")
            missing = [w for w in wanted if w.lower() not in text.lower()]
            print(f"   {scenario} {incident_id}: {len(wanted) - len(missing)} of {len(wanted)} texts")
            if missing:
                problems.append(f"{scenario} incident page does not show: {missing}")
            page.screenshot(path=str(out / f"{shot}.png"), full_page=True)

        print("4. Approvals")
        visit(page, base, "/action/approvals", problems)
        page.screenshot(path=str(out / "04_approvals.png"))

        print("5. Fix records (Catalog)")
        visit(page, base, "/catalog/fix-records", problems)
        page.wait_for_timeout(2000)
        text = page.inner_text("body")
        if "Fix records for" not in text:
            problems.append("Catalog > Fix records does not show its heading")
        page.screenshot(path=str(out / "05_fix_records.png"), full_page=True)

        print("6. Oversight")
        visit(page, base, "/oversight", problems)
        page.wait_for_timeout(2000)
        text = page.inner_text("body")
        if "Oversight" not in text or not any(v in text for v in ("ok", "concern", "serious")):
            problems.append("the Oversight page shows no reviews")
        page.screenshot(path=str(out / "06_oversight.png"), full_page=True)

        print("7. Audit: ledger and interval reviews")
        visit(page, base, "/audit", problems)
        page.screenshot(path=str(out / "07_audit_ledger.png"))
        visit(page, base, "/audit/reviews", problems)
        page.wait_for_timeout(2000)
        if "Interval reviews" not in page.inner_text("body"):
            problems.append("the Audit page has no Interval reviews tab")
        page.screenshot(path=str(out / "08_audit_interval_reviews.png"), full_page=True)

        print("8. System health")
        visit(page, base, "/health", problems)
        page.screenshot(path=str(out / "09_system_health.png"))

        print("9. Ask Aegis")
        visit(page, base, "/dashboard", problems)
        trigger = page.query_selector("button:has-text('Ask Aegis')")
        if trigger:
            trigger.click()
            page.wait_for_selector("aside.ask", timeout=5000)
            page.fill("aside.ask input.ctl", QUESTION)
            page.press("aside.ask input.ctl", "Enter")
            try:
                # The panel is busy (input disabled) until the stream ends, answer or error.
                # Polled from here, not with wait_for_function: the console's CSP forbids the
                # string evaluation that call needs.
                page.wait_for_timeout(1500)
                waited = 0
                while not page.locator("aside.ask input.ctl").is_enabled():
                    if waited >= 180:
                        raise TimeoutError("the stream did not end")
                    page.wait_for_timeout(2000)
                    waited += 2
                answer = page.inner_text("aside.ask .msg--agent:last-of-type")
                print(f"   answer: {answer[:200]!r}")
                if "couldn't answer" in answer or len(answer.strip()) < 20:
                    problems.append(f"Ask Aegis did not answer: {answer[:120]!r}")
            except Exception:  # a timeout: the stream did not end in 3 minutes
                problems.append("Ask Aegis did not finish within 3 minutes")
            page.wait_for_timeout(500)
        else:
            problems.append("no Ask Aegis button on the dashboard")
        page.screenshot(path=str(out / "10_ask_aegis.png"))

        browser.close()

    if page_errors:
        problems.append(f"uncaught page errors: {page_errors[:3]}")
    for item in problems:
        print(f"PROBLEM: {item}")
    print("Walkthrough finished." if not problems else "Walkthrough finished with problems.")
    return len(problems)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Aegis console walkthrough")
    parser.add_argument("--url", default="http://localhost:8090", help="Console base URL")
    parser.add_argument("--out", default="./screenshots", help="Directory for the screenshots")
    parser.add_argument("--email", default=None, help="Sign-in email")
    parser.add_argument("--password", default=None, help="Sign-in password (prefer the env var)")
    args = parser.parse_args()
    sys.exit(1 if capture_walkthrough(args.url, args.out, args.email, args.password) else 0)
