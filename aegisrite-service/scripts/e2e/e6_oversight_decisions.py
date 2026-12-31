# ruff: noqa: T201
"""Scenario E6 and E6b: Oversight reviews every decision; Audit reports on intervals.

From PLAN.md:
  "E6 Oversight reviews appear for every decision in E1-E5."
  "E6b Audit: a forced audit review produces a report covering E1-E5."

Run it after E1 to E5 (it reads the incident ids they kept in the state file, see flow.py).

Oversight (API-v2.md, "Oversight and Audit"): the schedule `oversight-review` runs every 60
seconds and reviews the decisions recorded since its cursor, one model call each, oldest first,
within OVERSIGHT_REVIEWS_PER_HOUR. So the reviews trickle in: the script waits until every
incident has the kinds of decision it should have (`EXPECTED`), then checks that every review has
a verdict, a reason and the model, marks one as agreed (and sees a second mark refused 409).

Audit: `POST /audit/reports:run` (Admin) starts the interval review; the script waits for the
new report in `GET /audit/reports`, and checks it is `complete` (a model answered), has a
sample, and read the incidents of E1 to E5.
"""

import argparse
import sys
import time
from typing import Any

from client import AegisClient, ApiError
from flow import Report, recall, sign_in

# decision_kind values (API-v2.md) each scenario's incident must have a review of, at least.
EXPECTED: dict[str, set[str]] = {
    "E1": {"diagnosis", "plan", "approval", "verify"},
    "E2": {"plan", "rejection", "approval"},
    "E3": {"verify", "plan"},
    "E4": {"plan"},
    "E5": {"gate"},
}
WAIT_MINUTES = 60


def reviews_of(client: AegisClient, incident_id: str) -> list[dict[str, Any]]:
    """Every Oversight review of one incident."""
    return list(
        client.get_data("/api/v1/oversight/reviews", incident_id=incident_id, limit=200)
    )


def missing_kinds(client: AegisClient, incidents: dict[str, str]) -> dict[str, set[str]]:
    """Per scenario, the decision kinds nobody reviewed yet."""
    out: dict[str, set[str]] = {}
    for scenario, incident_id in incidents.items():
        kinds = {str(r["decision_kind"]) for r in reviews_of(client, incident_id)}
        lacking = EXPECTED[scenario] - kinds
        if lacking:
            out[scenario] = lacking
    return out


def run_e6(dry_run: bool = False) -> str:
    """Run scenario E6 and E6b step by step."""
    if dry_run:
        print("=== SCENARIO E6: Oversight reviews and Audit reports ===")
        print("STEP 1: [dry-run] sign in as the Admin; read the incident ids of E1-E5")
        print("STEP 2: [dry-run] GET /api/v1/oversight/summary: a model is linked, not paused")
        print("STEP 3: [dry-run] GET /api/v1/oversight/reviews?incident_id=... until every")
        print(f"        incident has its kinds of decision reviewed: {EXPECTED}")
        print("STEP 4: [dry-run] every review has a verdict, a reason and the model; list the")
        print("        concern and serious ones")
        print("STEP 5: [dry-run] POST /oversight/reviews/{id}:agree; a second mark is 409")
        print("STEP 6: [dry-run] GET /agents/audit/runs: the hourly chain checks run as `audit`")
        print("STEP 7: [dry-run] POST /audit/reports:run {reason}: 202; the new report is complete,")
        print("        has a sample and findings, and GET /audit/reports/{id} answers")
        print("RESULT: DRY-RUN OK")
        return "DRY-RUN OK"

    rep = Report("E6", "Oversight reviews and Audit reports")
    rep.step("sign in; the incidents of E1 to E5")
    admin, _ = sign_in()
    state = recall()
    incidents = {
        s: str(state[s]["incident_id"])
        for s in EXPECTED
        if isinstance(state.get(s), dict) and state[s].get("incident_id")
    }
    print(f"  incidents: {incidents}")
    for scenario in EXPECTED:
        rep.check(scenario in incidents, f"{scenario} left an incident id (run it first)")
    if rep.problems:
        return rep.finish()
    rep.fact("incidents", incidents)

    try:
        rep.step("Oversight is switched on")
        summary = admin.get_data("/api/v1/oversight/summary", product=admin.product)
        print(f"  summary: {summary}")
        rep.check(bool(summary.get("has_model")), "a model is linked to Oversight")
        rep.check(not summary.get("paused"), "Oversight is not paused")

        rep.step(f"wait for the reviews of E1 to E5 (up to {WAIT_MINUTES} minutes)")
        deadline = time.time() + WAIT_MINUTES * 60
        lacking = missing_kinds(admin, incidents)
        last_print = 0.0
        while lacking and time.time() < deadline:
            if time.time() - last_print > 120:
                backlog = admin.get_data("/api/v1/oversight/summary", product=admin.product)
                print(f"  waiting for {lacking}; backlog {backlog.get('backlog')}")
                last_print = time.time()
            time.sleep(20)
            lacking = missing_kinds(admin, incidents)
        rep.timed("reviews_arrived")
        for scenario, kinds in lacking.items():
            rep.check(False, f"{scenario}: no review of {sorted(kinds)}")
        if not lacking:
            rep.check(True, "every incident has a review of each kind of decision it made")

        rep.step("what the reviews say")
        all_reviews: list[dict[str, Any]] = []
        for scenario, incident_id in incidents.items():
            rows = reviews_of(admin, incident_id)
            all_reviews += rows
            by: dict[str, list[str]] = {}
            for r in rows:
                by.setdefault(r["verdict"], []).append(r["decision_kind"])
            print(f"  {scenario} ({len(rows)} reviews): {by}")
            for r in rows:
                if r["verdict"] != "ok":
                    print(f"    {r['verdict'].upper()} {r['decision_kind']} ({r['agent']}): {r['reason']}")
        rep.check(
            all(r.get("reason") and r.get("verdict") and r.get("decision_summary") for r in all_reviews),
            f"every one of the {len(all_reviews)} reviews has a verdict, a reason and a summary",
        )
        rep.check(all(r.get("model") for r in all_reviews), "every review names the model")
        # A person closing an incident or giving feedback has no block of its own (kind `other`).
        rep.check(
            all(r.get("audit_block_id") for r in all_reviews if r["decision_kind"] != "other"),
            "every review of an agent's decision or an approval points at its ledger block",
        )
        # Every decision in E1 to E5 is a sound one (the happy paths, a rejection with an
        # instruction, a failed fix that was retried, a code change), so a `serious` verdict on an
        # agent's decision is a false alarm: counted and reported, not failed (the labelled set of
        # `make eval-oversight` is what gates the model).
        false_alarms = [
            f"{r['incident_ref']} {r['decision_kind']}"
            for r in all_reviews
            if r["verdict"] == "serious" and r["decision_kind"] != "other"
        ]
        print(f"  serious verdicts on agents' decisions (all sound): {len(false_alarms)}")
        rep.fact("serious_on_sound_decisions", false_alarms)
        rep.fact("reviews", len(all_reviews))
        rep.fact(
            "verdicts",
            {v: sum(1 for r in all_reviews if r["verdict"] == v) for v in ("ok", "concern", "serious")},
        )

        rep.step("a person marks a review; a second mark is refused")
        target = next((r for r in all_reviews if r["human_verdict"] is None), None)
        if target is not None:
            marked = admin.post_data(
                f"/api/v1/oversight/reviews/{target['id']}:agree",
                {"note": "Aegis v2 end-to-end validation: agreed"},
            )
            rep.check(marked["human_verdict"] == "agreed", "the review is marked agreed")
            try:
                admin.post_data(
                    f"/api/v1/oversight/reviews/{target['id']}:disagree", {"note": "second mark"}
                )
                rep.check(False, "a second mark is refused")
            except ApiError as exc:
                rep.check(exc.code == "ALREADY_MARKED", f"a second mark is refused: {exc.code}")
        else:
            rep.check(False, "a review nobody marked yet exists")

        rep.step("the hourly chain check runs under the audit agent")
        runs = admin.get_data("/api/v1/agents/audit/runs", limit=200)
        print(f"  audit agent: {len(runs)} runs")
        rep.check(len(runs) >= 1, "the Audit agent has recorded runs")

        rep.step("a forced Audit review writes a report")
        before = {r["id"] for r in admin.get_data("/api/v1/audit/reports", limit=100)}
        started = admin.post_data(
            "/api/v1/audit/reports:run",
            {"reason": "Aegis v2 end-to-end validation: a report covering E1 to E5"},
            ok=(202,),
        )
        print(f"  started: {started}")
        report = None
        deadline = time.time() + 15 * 60
        while report is None and time.time() < deadline:
            time.sleep(10)
            fresh = [r for r in admin.get_data("/api/v1/audit/reports", limit=100) if r["id"] not in before]
            report = fresh[0] if fresh else None
        rep.timed("audit_review")
        if rep.check(report is not None, "a new report appeared"):
            assert report is not None
            detail = admin.get_data(f"/api/v1/audit/reports/{report['id']}")
            print(
                f"  report {report['id']}: status={detail['status']} sample={detail['sample_size']} "
                f"findings={detail['findings_count']} model={detail.get('model')} "
                f"trigger={detail.get('trigger')}"
            )
            print(f"  summary: {str(detail['summary'])[:400]!r}")
            for f in detail["findings"]:
                print(f"    {f['severity']:8s} {f['title']}: {str(f['detail'])[:160]}")
            rep.check(detail["status"] == "complete", f"the report is {detail['status']}")
            rep.check(detail["sample_size"] > 0, f"a sample of {detail['sample_size']} incidents")
            sampled = {str(s["incident_id"]) for s in detail["sample"]}
            covered = sorted(s for s, i in incidents.items() if i in sampled)
            print(f"  scenarios whose incident is in the sample: {covered}")
            rep.check(bool(covered), "the sample holds incidents of E1 to E5")
            rep.check(bool(detail.get("model")), "the report names the model")
            rep.fact(
                "report",
                {
                    "id": report["id"],
                    "status": detail["status"],
                    "sample_size": detail["sample_size"],
                    "findings": detail["findings_count"],
                    "covered": covered,
                },
            )
    except (ApiError, TimeoutError, AssertionError, KeyError) as exc:
        rep.check(False, f"{type(exc).__name__}: {exc}")
    return rep.finish()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Scenario E6: Oversight and Audit")
    parser.add_argument("--dry-run", action="store_true", help="Print the steps, send nothing")
    args = parser.parse_args()
    outcome = run_e6(dry_run=args.dry_run)
    sys.exit(0 if outcome in ("PASS", "DRY-RUN OK") else 1)
