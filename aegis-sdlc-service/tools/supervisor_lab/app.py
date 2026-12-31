"""Supervisor Lab: a Streamlit page to test the SDLC graph (the AI Supervisor, every agent and the Dev Lead's team).

    streamlit run tools/supervisor_lab/app.py

Playground: your rules, the results you choose for each agent, the signals you send, the real Supervisor and Dev Lead
models; nothing is written anywhere. Live monitor: read-only view of the real work items in the SDLC database. See
README.md next to this file.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lab

st.set_page_config(page_title="Supervisor Lab", layout="wide")
st.title("Supervisor Lab")
st.caption(
    "The AI Supervisor decides every step; the Dev Lead runs the Coder and Dev QA. All on LangGraph, with checkpoints."
)

# ---------------------------------------------------------------- sidebar: settings


def _key_choice(label: str, now: str, help_text: str) -> str:
    choice: str = st.selectbox(
        label, lab.AGENT_KEYS, index=lab.AGENT_KEYS.index(now) if now in lab.AGENT_KEYS else 0, help=help_text
    )
    return choice


with st.sidebar:
    st.header("Settings")
    env_path = st.text_input("SDLC .env file", value=str(lab.REPO / ".env"))
    env: dict[str, str] = {}
    if Path(env_path).is_file():
        env = lab.read_env_file(Path(env_path))
        st.success(f"{len([k for k in env if k.startswith('SDLC_')])} SDLC_ settings read")
    else:
        env = {k: v for k, v in os.environ.items() if k.startswith("SDLC_")}
        if env:
            st.info(f"No .env file: using the {len(env)} SDLC_ settings of this process (the container)")
        else:
            st.warning("No .env file at that path; fill in the values below.")
    st.caption("Values the service uses inside Docker may not work from this machine: override them here.")
    overrides = {
        "SDLC_AEGIS_BASE_URL": st.text_input("Aegis / Public API URL", env.get("SDLC_AEGIS_BASE_URL", "")),
        "SDLC_SIGNING_KEY_FILE": st.text_input(
            "Signing key file (path on this machine)", env.get("SDLC_SIGNING_KEY_FILE", "")
        ),
        "SDLC_DATABASE_URL": st.text_input(
            "Database URL (postgresql+asyncpg://...)", env.get("SDLC_DATABASE_URL", ""), type="password"
        ),
    }
    borrow = "Until Aegis lists this key, borrow another agent's key (and its model), e.g. sdlc_planner."
    supervisor_key = _key_choice(
        "Supervisor calls Aegis as", env.get("SDLC_SUPERVISOR_AGENT_KEY", "sdlc_supervisor"), borrow
    )
    lead_key = _key_choice(
        "Dev Lead calls Aegis as", env.get("SDLC_DEV_LEAD_AGENT_KEY", "sdlc_dev_lead"), borrow
    )
    merged = {
        **env,
        **{k: v for k, v in overrides.items() if v},
        "SDLC_SUPERVISOR_AGENT_KEY": supervisor_key,
        "SDLC_DEV_LEAD_AGENT_KEY": lead_key,
    }
    settings = None
    try:
        settings = lab.load_settings(merged)
    except Exception as exc:
        st.error(f"Settings are not complete: {exc}")

tab_play, tab_live = st.tabs(["Playground", "Live monitor"])

# ---------------------------------------------------------------- playground


def _playground() -> lab.Playground:
    if "pg" not in st.session_state:
        st.session_state.pg = lab.Playground()
    pg: lab.Playground = st.session_state.pg
    return pg


def _rules_editor(name: str, path: Path, label: str) -> str:
    if name not in st.session_state:
        st.session_state[name] = path.read_text(encoding="utf-8")
    text: str = st.text_area(label, st.session_state[name], height=280, key=f"{name}_area")
    st.session_state[name] = text
    c1, c2 = st.columns(2)
    if c1.button("Reload from file", key=f"{name}_reload"):
        st.session_state[name] = path.read_text(encoding="utf-8")
        st.session_state.pop(f"{name}_area", None)
        st.rerun()
    if c2.button(
        "Save to file", key=f"{name}_save", help="Writes the file the service reads; restart the worker."
    ):
        path.write_text(text, encoding="utf-8")
        st.success(f"{path.name} saved")
    return text


with tab_play:
    pg = _playground()
    left, right = st.columns([2, 3])

    with left:
        st.subheader("1. Rules")
        rules_sup, rules_lead = st.tabs(["Supervisor rules", "Dev Lead rules"])
        with rules_sup:
            supervisor_rules = _rules_editor(
                "rules_supervisor", lab.SUPERVISOR_RULES, "Supervisor rules (R1...)"
            )
        with rules_lead:
            lead_rules = _rules_editor("rules_lead", lab.LEAD_RULES, "Dev Lead rules (T0...)")

        st.subheader("2. What the agents report")
        st.caption(
            "One row per agent run. Each agent takes its own rows in order; after its last row, that one repeats. "
            "The text is the evidence, plan, summary, reason or question."
        )
        if "script" not in st.session_state:
            st.session_state.script = list(lab.DEFAULT_SCRIPT)
        edited = st.data_editor(
            st.session_state.script,
            num_rows="dynamic",
            column_config={
                "outcome": st.column_config.SelectboxColumn(
                    "agent · result", options=list(lab.OUTCOME_CHOICES), required=True, width="medium"
                ),
                "text": st.column_config.TextColumn("text", width="large"),
            },
            width="stretch",
            key="script_editor",
        )
        rows: list[dict[str, Any]] = list(edited)
        script = [lab.make_outcome(r["outcome"], r.get("text") or "") for r in rows if r.get("outcome")]

        st.subheader("3. Run")
        c1, c2, c3 = st.columns(3)
        incident_id = c1.text_input("Incident id", pg.incident_id)
        max_rounds = int(
            c2.number_input("Rounds (Coder runs)", min_value=1, max_value=10, value=pg.max_rounds)
        )
        max_tokens = int(c3.number_input("Token budget", min_value=1_000, value=pg.max_tokens, step=100_000))
        d1, d2 = st.columns(2)
        pg.supervisor_down = d1.toggle("Simulate: Supervisor's model down", value=pg.supervisor_down)
        pg.lead_down = d2.toggle("Simulate: Dev Lead's model down", value=pg.lead_down)
        pg.set_script(script)

        deciders: tuple[Any, Any] = (None, None)
        if settings is not None:
            try:
                deciders = lab.make_deciders(settings, supervisor_key, lead_key, supervisor_rules, lead_rules)
            except Exception as exc:
                st.error(f"Cannot build the Supervisor and the Dev Lead: {exc}")
        state, question = lab.run(pg.status())

        b1, b2 = st.columns(2)
        if b1.button("New work item", type="primary"):
            fresh = lab.Playground(
                incident_id=incident_id,
                max_rounds=max_rounds,
                max_tokens=max_tokens,
                supervisor_down=pg.supervisor_down,
                lead_down=pg.lead_down,
            )
            fresh.set_script(script)
            st.session_state.pg = fresh
            with st.spinner("The Supervisor and the agents are working..."):
                lab.run(fresh.advance(*deciders))
            st.rerun()
        if state == "waiting_for_model" and b2.button("Continue (model back)"):
            with st.spinner("Continuing..."):
                lab.run(pg.advance(*deciders, wake=True))
            st.rerun()

        if state == "waiting_for_signal":
            if question:
                st.info(f"The work item waits for a person. Question: **{question}**")
            else:
                st.info("The work item waits for something from outside (CI, a merge, change requests...).")
            kinds = list(lab.SIGNALS)
            kind = st.selectbox("Signal", kinds, index=0 if question else 1)
            text = st.text_input("Text (the answer, CI detail or review comment)")
            if st.button("Send signal"):
                try:
                    signal = lab.make_signal(kind, text)
                except Exception as exc:
                    st.error(f"Not a valid signal: {exc}")
                else:
                    with st.spinner("The Supervisor is deciding..."):
                        lab.run(pg.send(signal, *deciders))
                    st.rerun()
        elif state == "waiting_for_model":
            st.warning(
                "Paused: waiting for a decider's model. Fix it (or turn the simulation off) and Continue."
            )
        elif state == "ended":
            st.success(f"The work item ended: {pg.item.status.value}.")

    with right:
        st.subheader("Timeline")
        if not pg.timeline:
            st.caption("Press **New work item** to start.")
        else:
            st.caption(
                f"Work item now: **{pg.item.status.value}**, round {pg.item.round}. "
                f"Agent runs: {', '.join(f'{k}: {v}' for k, v in pg.runs.items()) or 'none'}."
            )
        icons = {
            "decision": "🧭",
            "lead": "👷",
            "agent": "🔧",
            "written": "📝",
            "signal": "📨",
            "paused": "⏸️",
        }
        for i, entry in enumerate(pg.timeline, start=1):
            with st.expander(
                f"{i}. {icons.get(entry.kind, '•')} {entry.title}", expanded=entry.kind in ("paused",)
            ):
                if entry.data:
                    st.json(entry.data)

        st.subheader("Graph state and checkpoints")
        if pg.timeline:
            st.caption(
                f"Thread `{pg.thread_id}` (in memory for the playground; the service keeps it in PostgreSQL). "
                "The Dev team's checkpoints have their own namespace; each agent's turns are a thread of their own "
                "in the service."
            )
            st.json(lab.run(pg.state()), expanded=False)
            history = lab.run(pg.checkpoints())
            st.caption(f"{len(history)} checkpoints saved (newest first)")
            st.dataframe(history, width="stretch")

# ---------------------------------------------------------------- live monitor

with tab_live:
    st.caption("Read-only: the work items in the SDLC database this sidebar points at.")
    if settings is None:
        st.info("Complete the settings in the sidebar (the database URL is needed).")
    else:
        if st.button("Refresh"):
            st.rerun()
        try:
            items = lab.run(lab.list_items(settings))
        except Exception as exc:
            st.error(f"Cannot read the database: {exc}")
            items = []
        if items:
            st.dataframe(items, width="stretch")
            labels = {
                f"{it['incident_id']} · {it['status']} · {str(it['id'])[:8]}": str(it["id"]) for it in items
            }
            chosen = st.selectbox("Work item", list(labels))
            item_id = labels[chosen]
            detail = lab.run(lab.item_detail(settings, item_id))

            st.subheader("Supervisor, Dev Lead and limit decisions")
            ai = [d for d in detail["decisions"] if d["stage"] in ("supervisor", "dev_lead", "limit")]
            if not ai:
                st.caption("None yet (no decision on this item, or it ran before this branch).")
            for d in ai:
                inp = d.get("input") or {}
                with st.expander(
                    f"{d['at']}  ·  {d['stage']}  ·  {d['decision']}  ·  rule {inp.get('rule_applied') or '-'}"
                ):
                    st.write(d["rationale"])
                    st.json(inp)

            c1, c2 = st.columns(2)
            with c1:
                st.subheader("Stage runs")
                st.dataframe(detail["stage runs"], width="stretch")
                st.subheader("Questions")
                st.dataframe(detail["questions"], width="stretch")
                st.subheader("Inbox (signals kept for the graph)")
                st.dataframe(detail["inbox"], width="stretch")
            with c2:
                st.subheader("Events to Aegis")
                st.dataframe(
                    [{k: v for k, v in e.items() if k != "data"} for e in detail["events"]], width="stretch"
                )
                st.subheader("Lessons kept")
                st.dataframe(detail["lessons"], width="stretch")
                st.subheader("All decisions (audit log)")
                st.dataframe(
                    [
                        {k: d[k] for k in ("at", "stage", "decision", "rationale")}
                        for d in detail["decisions"]
                    ],
                    width="stretch",
                )

            st.subheader("LangGraph checkpoints of this work item")
            try:
                checkpoints = lab.run(lab.item_checkpoints(settings, item_id))
            except Exception as exc:
                st.error(f"Cannot read the checkpoints: {exc}")
                checkpoints = []
            if not checkpoints:
                st.caption("No checkpoints yet (the graph has not run for this item).")
            else:
                st.dataframe(
                    [{k: c[k] for k in ("step", "source", "namespace", "created")} for c in checkpoints],
                    width="stretch",
                )
                st.caption("Newest state:")
                st.json(checkpoints[0]["state"], expanded=False)
        elif settings is not None:
            st.caption("No work items found.")
