# Supervisor Lab

A local Streamlit page to test the AI Supervisor and Pre QA on LangGraph (step 1a). It is a test tool: not part of
the service, its image or its CI.

## Run

From the repository root, in the service's Python environment (Python 3.12, `uv sync` done):

```bash
uv pip install -r tools/supervisor_lab/requirements.txt
streamlit run tools/supervisor_lab/app.py
```

In the sidebar, point it at an SDLC `.env` and override what only works inside Docker:

| Setting | Needed for | Note |
|---|---|---|
| Aegis / Public API URL | Playground (the Supervisor's model) | The URL the service calls the gateway on, reachable from this machine |
| Signing key file | Playground | The service's signing key, as a path on this machine; Aegis must know its public key (the running SDLC service publishes it) |
| Supervisor calls Aegis as | Playground | `sdlc_planner` (or another existing key) until Aegis lists `sdlc_supervisor` |
| Database URL | Live monitor (and settings) | `postgresql+asyncpg://...` to the SDLC database, reachable from this machine |

## Playground

1. **Rules**: the Supervisor's rules, prefilled from `src/aegis_sdlc/prompts/supervisor/rules.md`. Edits apply to the
   playground only, until you press **Save to rules.md** (then restart the worker for the service to use them).
2. **What Pre QA reports**: one row per Pre QA run, in order (reproduced in the code or the environment, not
   reproduced, a question, failed, or an error).
3. **Run**: **New work item** starts the graph. The real Supervisor model decides each step. When it asks a person,
   answer in the box and the graph resumes. **Simulate: the model is down** shows the pause; switch it off and press
   **Continue**: the graph goes on from its checkpoint without running Pre QA again.

The timeline shows every Supervisor decision (action, rule, reason, guidance, the model, refused replies, what it
saw), every Pre QA run (and the guidance it got), and what the service would write on the work item (status,
events to Aegis, fields). Below it: the graph state and its checkpoints. Nothing is written to any database.

## Live monitor

Read-only view of the real work items (newest first). For one item: the Supervisor's decisions with their rules,
stage runs, questions, events sent to Aegis, the audit log, and the LangGraph checkpoints of its thread.
