# ruff: noqa: T201
"""Runner for Aegis v2 end-to-end integration scenarios (E1 to E8).

Runs all scenario scripts in sequential order, records timings and execution results,
and outputs results.json and results.md to a specified directory.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

# (code, title, script, extra arguments of a live run). E6 reads the incidents E1 to E5 left in the
# state file, so the order matters; the state file is `state.json` in the output directory.
SCENARIOS = [
    ("E1", "Known fault E2E flow", "e1_known_fault.py", []),
    ("E2", "New anomaly rejection & re-plan", "e2_anomaly_rejection.py", []),
    ("E3", "Verify failure retry loop", "e3_verify_failure_retry.py", []),
    ("E4", "Code change needed flow", "e4_code_change_needed.py", []),
    ("E5", "Kill switch activation and release", "e5_killswitch.py", ["--with-incident"]),
    ("E6", "Oversight decisions and Audit report", "e6_oversight_decisions.py", []),
    ("E7", "Assistant & 7-agent run counts", "e7_assistant_and_agents.py", ["--generate"]),
    ("E8", "Upgrade path verification", "e8_upgrade.py", []),
]


def run_all(dry_run: bool = False, out_dir: str = "./e2e-results") -> int:
    """Run E1-E8 scenarios in order and write reports."""
    script_dir = Path(__file__).parent.resolve()
    target_out = Path(out_dir).resolve()
    target_out.mkdir(parents=True, exist_ok=True)

    print(f"Starting Aegis v2 E2E test run (dry_run={dry_run})")
    print(f"Output directory: {target_out}")
    print("=" * 70)

    results = []
    overall_start = time.time()

    env = {**os.environ, "AEGIS_E2E_STATE": str(target_out / "state.json")}
    for code, title, script_name, live_args in SCENARIOS:
        script_path = script_dir / script_name
        print(f"\n---> Running {code}: {title} ({script_name})")
        t0 = time.time()
        cmd = [sys.executable, str(script_path)]
        cmd += ["--dry-run"] if dry_run else live_args

        proc = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env
        )
        duration = round(time.time() - t0, 3)

        outcome = "FAIL"
        for line in reversed(proc.stdout.splitlines()):
            line = line.strip()
            if line.startswith("RESULT:"):
                outcome = line.replace("RESULT:", "").strip()
                break

        if proc.returncode != 0 and outcome not in ("BLOCKED", "DRY-RUN OK"):
            outcome = "FAIL"

        print(f"Outcome: {outcome} ({duration}s)")
        results.append(
            {
                "scenario": code,
                "title": title,
                "script": script_name,
                "result": outcome,
                "duration_s": duration,
                "exit_code": proc.returncode,
                "stdout": proc.stdout,
                "stderr": proc.stderr,
            }
        )

    total_duration = round(time.time() - overall_start, 3)

    pass_count = sum(1 for r in results if r["result"] == "PASS")
    dryrun_count = sum(1 for r in results if r["result"] == "DRY-RUN OK")
    blocked_count = sum(1 for r in results if r["result"] == "BLOCKED")
    fail_count = sum(1 for r in results if r["result"] == "FAIL")

    summary_data = {
        "timestamp": datetime.now(UTC).isoformat(),
        "dry_run": dry_run,
        "total_duration_s": total_duration,
        "counts": {
            "passed": pass_count,
            "dry_run_ok": dryrun_count,
            "blocked": blocked_count,
            "failed": fail_count,
        },
        "results": results,
    }
    json_path = target_out / "results.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(summary_data, f, indent=2)

    if dry_run:
        summary_line = (
            f"- **Status Summary:** {pass_count} Passed, {dryrun_count} Dry-run OK, "
            f"{blocked_count} Blocked, {fail_count} Failed"
        )
    else:
        summary_line = (
            f"- **Status Summary:** {pass_count} Passed, {blocked_count} Blocked, "
            f"{fail_count} Failed"
        )

    md_lines = [
        "# Aegis v2 End-to-End Test Run Summary",
        "",
        f"- **Execution Time:** {summary_data['timestamp']}",
        f"- **Mode:** {'Dry Run (no requests sent)' if dry_run else 'Live Stack'}",
        f"- **Total Duration:** {total_duration}s",
        summary_line,
        "",
        "## Scenario Results",
        "",
        "| Scenario | Title | Result | Duration | Notes |",
        "|---|---|:---:|:---:|---|",
    ]

    for r in results:
        if r["result"] == "BLOCKED":
            note = "Blocked: see stdout in results.json"
        elif r["result"] == "DRY-RUN OK":
            note = "Dry run: steps listed, nothing sent"
        elif r["result"] == "PASS":
            note = "Live run passed"
        else:
            note = "Failed: see stdout in results.json"
        md_lines.append(
            f"| **{r['scenario']}** | {r['title']} | `{r['result']}` | "
            f"{r['duration_s']}s | {note} |"
        )

    md_lines.append("")
    md_lines.append("## Observations")
    if dry_run:
        md_lines.append("- A dry run lists the steps of every scenario and sends nothing.")
    else:
        md_lines.append(
            "- A live run sends real events and model calls; the sender, reviewer and Admin "
            "variables are described in `flow.py`."
        )
    md_lines.append("")

    md_path = target_out / "results.md"
    with open(md_path, "w", encoding="utf-8") as f:
        f.write("\n".join(md_lines))

    print("\n" + "=" * 70)
    print("\n".join(md_lines[:15]))
    print(f"\nWrote results to {json_path} and {md_path}")

    return 1 if fail_count > 0 else 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run all Aegis v2 E2E scenarios")
    parser.add_argument("--dry-run", action="store_true", help="Execute in dry-run mode")
    parser.add_argument("--out", default="./e2e-results", help="Directory for output results")
    args = parser.parse_args()
    sys.exit(run_all(dry_run=args.dry_run, out_dir=args.out))
