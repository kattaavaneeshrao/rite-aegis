"""Local-only SDLC console screen (no sign-in). Talks to `aegis-sdlc console` (the JSON API).

    pip install -r console/requirements.txt
    streamlit run console/streamlit_app.py

Set SDLC_CONSOLE_API to point elsewhere (default http://127.0.0.1:8095).
Every step is written as a plain sentence for non-technical readers; the raw data stays one click away.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from typing import Any

import httpx
import streamlit as st

API = os.environ.get("SDLC_CONSOLE_API", "http://127.0.0.1:8095").rstrip("/")
REFRESH_SECONDS = 2
FINISHED = {"REJECTED", "NOT_REPRODUCIBLE", "RESOLVED", "CLOSED", "FAILED", "CANCELLED"}

# (key, name, what it does in plain words)
AGENTS = [
    ("intake", "Reception", "Receives the fix request and checks that a person approved it."),
    ("orchestrator", "Coordinator", "Hands the work from one agent to the next."),
    (
        "pre_qa",
        "Pre QA",
        "Tries the problem on the running app to confirm it is real, and decides whether "
        "it is a code problem or an environment problem.",
    ),
    ("planner", "Planner", "Reads the code and similar past fixes, then writes a step-by-step plan."),
    ("coder", "Coding agent", "Changes the code and adds new tests that prove the fix."),
    (
        "tester",
        "Dev QA",
        "Runs the tests: the new tests must fail on the old code and pass on the fixed code.",
    ),
    ("scanner", "Security scan", "Scans the change for leaked secrets and known security problems."),
    (
        "reviewer",
        "Code reviewer",
        "Reviews the change like a senior developer and can send it back (up to 3 times).",
    ),
    ("publisher", "PR agent", "Opens the pull request so a person can review and merge it."),
    (
        "deploy_checker",
        "Deployment checker",
        "Waits for the merge and the deployment, then checks the app runs the new version.",
    ),
    ("post_qa", "Post QA", "Repeats the same checks on the deployed app to confirm the problem is gone."),
]
FLOW = [a for a in AGENTS if a[0] not in ("intake", "orchestrator")]
NAME = {key: name for key, name, _ in AGENTS}
PURPOSE = {key: purpose for key, _, purpose in AGENTS}

STATUS_TEXT = {
    "RECEIVED": "Request received",
    "ACCEPTED": "Accepted, waiting for a free slot",
    "PRE_QA": "Checking the problem on the running app",
    "PLANNING": "Planning the fix",
    "CODING": "Writing the fix",
    "WRITING_TEST": "Writing a test",
    "TESTING": "Testing the fix",
    "SCANNING": "Security check of the change",
    "REVIEWING": "Code review",
    "PR_OPEN": "Pull request opened, waiting for the automatic checks (CI)",
    "DONE": "Ready: waiting for a person to merge the pull request",
    "MERGED": "Merged by a person: waiting for the new version to be deployed",
    "DEPLOYING": "Merged: waiting for the new version to be deployed",
    "POST_QA": "Checking the fix on the deployed app",
    "RESOLVED": "Fixed and confirmed on the deployed app",
    "CLOSED": "Closed",
    "NEEDS_INFO": "Waiting for a person to answer a question",
    "ENVIRONMENT_ISSUE": "Not a code problem: the environment needs fixing by a person",
    "NOT_REPRODUCIBLE": "The problem could not be reproduced, so the work stopped",
    "REJECTED": "Rejected",
    "FAILED": "Stopped: the work could not be completed",
    "CANCELLED": "Cancelled",
}


class ApiError(Exception):
    """The console API answered with an error."""


def call(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 15.0) -> Any:
    """Call the console API; raise `ApiError` with a plain message on any failure."""
    try:
        response = httpx.request(method, f"{API}{path}", json=body, timeout=timeout)
    except httpx.HTTPError as exc:
        raise ApiError(f"cannot reach the console API at {API}: {exc}") from exc
    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code >= 400:
        message = data.get("error") if isinstance(data, dict) else None
        raise ApiError(message or f"HTTP {response.status_code}: {response.text[:200]}")
    return data


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).astimezone()
    except ValueError:
        return None


def clock(value: str | None) -> str:
    """Local HH:MM:SS of an ISO time."""
    moment = parse_time(value)
    return moment.strftime("%H:%M:%S") if moment else ""


def duration(seconds: float | None) -> str:
    if seconds is None:
        return ""
    total = int(seconds)
    return f"{total // 60}m {total % 60:02d}s" if total >= 60 else f"{total}s"


def elapsed(start: str | None, end: str | None) -> float | None:
    begin = parse_time(start)
    if begin is None:
        return None
    finish = parse_time(end) or datetime.now().astimezone()
    return (finish - begin).total_seconds()


def as_dict(value: Any) -> dict[str, Any]:
    """A step's `args` may be a JSON string; return a dict either way."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            loaded = json.loads(value)
        except ValueError:
            return {}
        return loaded if isinstance(loaded, dict) else {}
    return {}


def humanize(text: str) -> str:
    text = text.replace("_", " ").strip()
    return text[:1].upper() + text[1:] if text else text


# ---------------------------------------------------------------- plain-language steps


def describe_tool(step: dict[str, Any]) -> tuple[str, str]:
    """(icon + sentence of what the agent did, what it saw) for a tool call."""
    tool = step["input"].get("tool", "")
    args = as_dict(step["input"].get("args"))
    out = step["output"] or {}
    seen = str(out.get("observation") or "")
    if out.get("refused"):
        return f"⛔ Tried to use **{tool}**, but the safety rules blocked it", seen
    if tool == "list_files":
        where = args.get("path") or "the whole project"
        return f"📂 Looked at the list of files in **{where}**", seen
    if tool == "view":
        return f"📄 Opened the file **{args.get('path', '?')}** (from line {args.get('start', 1)})", seen
    if tool == "search":
        return f"🔎 Searched the code for “{args.get('pattern', '')}”", seen
    if tool == "app_request":
        method, path = args.get("method", "GET"), args.get("path", "/")
        answer = ""
        first = seen.splitlines()[0] if seen else ""
        if first.startswith("status:"):
            answer = f" — the app answered **{first.split(':', 1)[1].strip()}**"
        body = seen.split("body:", 1)[1].strip() if "body:" in seen else ""
        if body:
            answer += f" with `{body[:120]}`"
        return f"🌐 Tried the live app: **{method} {path}**{answer}", seen
    if tool == "kb_search":
        query = args.get("query") or args.get("text") or ""
        return f"📚 Looked for similar past incidents{f': “{query}”' if query else ''}", seen
    if tool in ("edit", "propose_edits"):
        files = sorted(
            {
                line.strip()
                for line in str(args.get("blocks", "")).splitlines()
                if line.strip().endswith((".py", ".js", ".ts", ".java", ".go", ".md", ".txt"))
            }
        )
        summary = args.get("summary") or ""
        what = f" in {', '.join(files[:4])}" if files else ""
        return f"✏️ Changed the code{what}{f' — {summary}' if summary else ''}", seen
    if tool == "run_tests":
        first = next((line for line in seen.splitlines() if line.strip()), "")
        return f"🧪 Ran the tests{f' — {first[:140]}' if first else ''}", seen
    if tool in ("finish", "finish_forced", "submit"):
        return "🏁 Finished its work and handed in the result", seen
    return f"🛠️ Used the tool **{tool}**", seen


def describe_other(step: dict[str, Any]) -> str:
    """A plain sentence for decisions, checks and events."""
    decision = str(step.get("decision") or "")
    why = str(step.get("rationale") or "")
    inp, out = step["input"] or {}, step["output"] or {}
    if decision.startswith("admit "):
        return (
            f"➡️ Handed the work to **{NAME.get(str(inp.get('stage')), humanize(str(inp.get('stage', ''))))}**"
        )
    if decision == "received":
        return "📥 Received the fix request for incident " + str(inp.get("incident_id", ""))
    if decision == "stage_start":
        limits = out.get("limits") or {}
        extra = ""
        if limits:
            extra = (
                f" (allowed up to {limits.get('max_steps')} steps / {duration(limits.get('max_seconds'))})"
            )
        return f"▶️ {NAME.get(step['stage'], humanize(step['stage']))} started{extra}"
    if decision == "work context read":
        return "📋 Read the incident details sent by Aegis"
    if decision == "work context unavailable":
        return "⚠️ Could not read the incident details from Aegis"
    if decision == "prompt":
        return f"📜 Loaded its instructions (version {why})"
    if decision == "repo map built":
        return f"🗺️ Made a map of the most relevant files ({why})"
    if decision.startswith("queue "):
        target = decision.split(" ", 1)[1]
        return f"✅ {humanize(why)} → next: {STATUS_TEXT.get(target, humanize(target))}"
    if decision in ("stage_finished", "finished"):
        return "🏁 Finished"
    if decision == "plan ready":
        return f"🗺️ The plan for the fix is ready: {why}"
    if decision == "blockers":
        return f"🚧 The reviewer found problems that must be fixed: {why}"
    if decision == "approve":
        return f"👍 Approved the change ({why})"
    if decision == "review_started":
        return "👀 The code review started (it sees only the change, the plan, the tests and the scan notes)"
    if decision == "clean":
        return "🛡️ No new security problems found"
    if decision == "published":
        return "📬 Opened the pull request; waiting for the automatic checks (CI)"
    if decision == "done":
        return "✅ The automatic checks (CI) passed; a person can now review and merge"
    if decision == "ci_green":
        return "✅ CI is green"
    if decision.startswith("merged"):
        return f"🔀 The pull request was merged ({why})"
    if decision.startswith("deployed"):
        return f"🚀 The new version is live: {why}"
    if decision == "verified":
        return f"🔁 Checked the deployed app again: {why}"
    if decision == "resolved":
        return f"🎉 Problem solved: {why}"
    if why and decision and why != decision:
        return f"• {humanize(decision)}: {why}"
    text = why or decision
    return f"• {humanize(text)}" if text else f"• {humanize(step['kind'])}"


def render_step(step: dict[str, Any], show_raw: bool) -> None:
    agent = NAME.get(step["stage"], humanize(step["stage"]))
    head = f"**{clock(step['at'])} · {agent}**"
    with st.container(border=True):
        if step["kind"] == "tool_call":
            sentence, seen = describe_tool(step)
            st.markdown(f"{head} — {sentence}")
            if step.get("rationale"):
                st.markdown(f"💭 *Thinking:* {step['rationale']}")
            if seen:
                with st.expander("What it saw"):
                    st.code(seen[:6000])
        elif step["kind"] == "model_call":
            out = step["output"] or {}
            tokens = f"{out.get('input_tokens', 0):,} tokens read, {out.get('output_tokens', 0):,} written"
            retry = " (had to retry)" if (out.get("attempts") or 1) > 1 else ""
            st.markdown(f"{head} — 🤖 Asked the AI model what to do next{retry} · {tokens}")
        else:
            st.markdown(f"{head} — {describe_other(step)}")
        if show_raw:
            with st.expander("Technical details"):
                st.json(
                    {k: step[k] for k in ("kind", "decision", "rationale", "input", "output")}, expanded=False
                )


# ---------------------------------------------------------------- numbers per agent


def agent_numbers(steps: list[dict[str, Any]], runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows = []
    for key, name, purpose in FLOW:
        mine = [s for s in steps if s["stage"] == key]
        my_runs = [r for r in runs if r["stage"] == key]
        model = [s for s in mine if s["kind"] == "model_call"]
        tools = [s for s in mine if s["kind"] == "tool_call"]
        if my_runs:
            last = my_runs[-1]
            state = {
                "succeeded": "✅ done",
                "running": "🔄 working",
                "dispatched": "🔄 starting",
                "failed": "❌ failed",
                "abandoned": "❌ stopped",
            }.get(last["status"], last["status"])
            spent = sum(
                elapsed(r.get("started_at") or r["dispatched_at"], r.get("finished_at")) or 0 for r in my_runs
            )
        else:
            state, spent = "⚪ not started", None
        rows.append(
            {
                "Agent": name,
                "Status": state,
                "Time taken": duration(spent),
                "Times run": len(my_runs),
                "Actions": len(tools),
                "Blocked actions": sum(1 for s in tools if (s["output"] or {}).get("refused")),
                "AI calls": len(model),
                "AI retries": sum(1 for s in model if ((s["output"] or {}).get("attempts") or 1) > 1),
                "Tokens used": sum(
                    int((s["output"] or {}).get("input_tokens") or 0)
                    + int((s["output"] or {}).get("output_tokens") or 0)
                    for s in model
                ),
                "What it does": purpose,
            }
        )
    return rows


def now_sentence(item: dict[str, Any], steps: list[dict[str, Any]]) -> str:
    status = STATUS_TEXT.get(item["status"], humanize(item["status"]))
    stage = item.get("current_stage")
    if item["status"] in FINISHED or not stage:
        return status
    mine = [s for s in steps if s["stage"] == stage]
    last = next((s for s in reversed(mine) if s["kind"] == "tool_call"), None)
    doing = f" Last thing it did: {describe_tool(last)[0]}" if last else ""
    return f"{status}. **{NAME.get(stage, stage)}** is working on it ({len(mine)} steps so far).{doing}"


# ---------------------------------------------------------------- page


def fetch_steps(item_id: str) -> list[dict[str, Any]]:
    cache = st.session_state.setdefault("steps", {})
    steps: list[dict[str, Any]] = cache.setdefault(item_id, [])
    after = steps[-1]["id"] if steps else 0
    try:
        while True:
            batch = call("GET", f"/api/items/{item_id}/steps?after={after}&limit=500")
            steps.extend(batch)
            if len(batch) < 500:
                break
            after = batch[-1]["id"]
    except ApiError as exc:
        st.error(str(exc))
    return steps


def render_live(item_id: str) -> None:
    try:
        detail = call("GET", f"/api/items/{item_id}")
    except ApiError as exc:
        st.error(str(exc))
        return
    item, runs = detail["item"], detail["stage_runs"]
    steps = fetch_steps(item_id)

    st.header(f"Incident {item['incident_id']}")
    st.caption(
        f"Repository {item['repo_full_name']} · started {clock(item['created_at'])} · fix attempt {max(item['round'], 1)}"
    )
    finished = item["status"] in FINISHED
    box = st.success if item["status"] == "RESOLVED" else st.error if finished else st.info
    box(now_sentence(item, steps))
    if item.get("reason"):
        st.warning(f"Why: {humanize(item['reason'])}. {item.get('reason_detail') or ''}")
    if item.get("pr_url"):
        st.markdown(f"Pull request: [#{item['pr_number']}]({item['pr_url']})")
    for q in detail["questions"]:
        if not q["answered_at"]:
            st.warning(
                f"❓ {NAME.get(q['stage'], q['stage'])} asks: {q['question']}  (answer it under Actions below)"
            )

    # the flow, left to right
    cols = st.columns(len(FLOW))
    numbers = agent_numbers(steps, runs)
    for col, row in zip(cols, numbers, strict=True):
        col.markdown(f"**{row['Agent']}**")
        col.caption(f"{row['Status']} {row['Time taken']}".strip())

    tokens = sum(r["Tokens used"] for r in numbers)
    m1, m2, m3, m4 = st.columns(4)
    m1.metric(
        "Total time", duration(elapsed(item["created_at"], None if not finished else item["updated_at"]))
    )
    m2.metric("Actions taken", sum(r["Actions"] for r in numbers))
    m3.metric("AI calls", sum(r["AI calls"] for r in numbers))
    m4.metric("Tokens used", f"{tokens:,}")

    tab_story, tab_numbers, tab_result = st.tabs(
        ["What happened, step by step", "How each agent did", "Results"]
    )
    with tab_story:
        f1, f2, f3 = st.columns([3, 1, 1])
        chosen = f1.multiselect(
            "Show only these agents (empty = all)",
            [k for k, _, _ in AGENTS],
            format_func=lambda k: NAME[k],
            key=f"agents-{item_id}",
        )
        newest_first = f2.toggle("Newest first", value=True, key=f"order-{item_id}")
        show_ai = f3.toggle("Show AI calls", value=False, key=f"ai-{item_id}")
        show_raw = st.toggle("Show technical details", value=False, key=f"raw-{item_id}")
        shown = [
            s
            for s in steps
            if (not chosen or s["stage"] in chosen) and (show_ai or s["kind"] != "model_call")
        ]
        st.caption(f"{len(shown)} of {len(steps)} steps")
        for step in reversed(shown) if newest_first else shown:
            render_step(step, show_raw)
    with tab_numbers:
        st.dataframe(numbers, hide_index=True, use_container_width=True)
        st.caption(
            "Dev QA, Security scan, PR agent and Deployment checker are fixed programs, not AI, so they show no AI "
            "calls; their work is in the step list and under Results."
        )
        st.download_button(
            "Download all steps (JSON)",
            json.dumps(steps, indent=1),
            file_name=f"{item['incident_id']}-steps.json",
        )
    with tab_result:
        for run in runs:
            if run.get("result"):
                with st.expander(
                    f"{NAME.get(run['stage'], run['stage'])} — result (attempt {run['attempt']}, round {run['round']})"
                ):
                    st.json(run["result"], expanded=2)
        if item.get("summary"):
            with st.expander("Summary of the whole work"):
                st.json(item["summary"], expanded=2)
        if detail.get("sub_ledger"):
            with st.expander("Ledger (what is sent back to Aegis)"):
                st.json(detail["sub_ledger"], expanded=2)


def act(label: str, help_text: str, path: str, body: dict[str, Any], key: str) -> None:
    if st.button(label, key=key, help=help_text, use_container_width=True):
        try:
            result = call("POST", path, body, timeout=140.0)
            status = result["item"]["status"] if isinstance(result, dict) and "item" in result else ""
            st.success(f"{label}: done{f' — now {STATUS_TEXT.get(status, status)}' if status else ''}")
        except ApiError as exc:
            st.error(f"{label}: {exc}")


def render_actions(item_id: str, health: dict[str, Any]) -> None:
    st.subheader("Actions")
    text = st.text_input("Reason, note, answer or review comments", key=f"text-{item_id}")
    base = f"/api/items/{item_id}"
    row1 = st.columns(3)
    row2 = st.columns(3)
    with row1[0]:
        act(
            "Cancel",
            "Stop this work item",
            f"{base}/cancel",
            {"reason": text or "cancelled from the console"},
            f"cancel-{item_id}",
        )
    with row1[1]:
        try:
            open_q = [q for q in call("GET", base)["questions"] if not q["answered_at"]]
        except ApiError:
            open_q = []
        if open_q:
            act(
                "Answer question",
                "Send the text above as the answer",
                f"{base}/answer",
                {"question_id": open_q[0]["id"], "answer": text},
                f"answer-{item_id}",
            )
        else:
            st.button(
                "Answer question",
                disabled=True,
                help="No open question",
                key=f"answer-off-{item_id}",
                use_container_width=True,
            )
    with row1[2]:
        act(
            "Request changes",
            "Send the text above as review comments",
            f"{base}/changes-requested",
            {"comments": text},
            f"changes-{item_id}",
        )
    with row2[0]:
        act(
            "Environment fixed",
            "Tell the service a person fixed the environment",
            f"{base}/environment-resolved",
            {"note": text or "resolved from the console"},
            f"env-{item_id}",
        )
    with row2[1]:
        act(
            "Revert",
            "Open a pull request that undoes the merged fix",
            f"{base}/revert",
            {"reason": text or "reverted from the console"},
            f"revert-{item_id}",
        )
    if health.get("demo"):
        with row2[2]:
            act(
                "Merge PR (as reviewer)",
                "Demo only: plays the person who merges the pull request",
                "/api/demo/merge",
                {"item_id": item_id},
                f"merge-{item_id}",
            )


def main() -> None:
    st.set_page_config(page_title="SDLC console", layout="wide")
    try:
        health = call("GET", "/api/health")
        items = call("GET", "/api/items?limit=50")
    except ApiError as exc:
        st.error(str(exc))
        st.stop()
    with st.sidebar:
        st.title("SDLC console")
        st.caption("Watch the AI agents fix a problem, step by step. Local testing only.")
        stopped = st.toggle("Pause all work", value=health["stopped"])
        if stopped != health["stopped"]:
            try:
                call("POST", "/api/control/stop", {"stopped": stopped, "reason": "paused from the console"})
            except ApiError as exc:
                st.error(str(exc))
        if health["demo"] and st.button("Start demo incident", type="primary", use_container_width=True):
            try:
                created = call("POST", "/api/demo/submit", {}, timeout=140.0)
                st.session_state["selected"] = created["id"]
                st.rerun()
            except ApiError as exc:
                st.error(str(exc))
        st.divider()
        st.caption("Work items")
        for item in items:
            label = f"{item['incident_id']} — {STATUS_TEXT.get(item['status'], item['status'])}"
            if st.button(label, key=f"pick-{item['id']}", use_container_width=True):
                st.session_state["selected"] = item["id"]
        with st.expander("Who are the agents?"):
            for _, name, purpose in FLOW:
                st.markdown(f"**{name}** — {purpose}")
    selected = st.session_state.get("selected") or (items[0]["id"] if items else None)
    if selected is None:
        st.info("No work items yet. Press **Start demo incident** in the left panel.")
        return
    status = next((i["status"] for i in items if i["id"] == selected), "")
    live = st.fragment(run_every=None if status in FINISHED else REFRESH_SECONDS)(render_live)
    live(selected)
    render_actions(selected, health)


main()
