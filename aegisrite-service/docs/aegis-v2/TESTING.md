# Aegis v2 test materials

What is in `scripts/e2e/`, how to run it, and what each scenario proves. It supports the
"Testing and validation" section of `PLAN.md` (scenarios E1 to E8). Every endpoint, field and
header the scripts use was checked against `backend/app/api/v1/*.py` and `backend/app/schemas/*.py`.

> **Live run, 2026-10-30 and 31** (`aegis-v2`, local stack, Qwen 3.6 on the DGX): every scenario has real calls
> now and `RESULTS.md` (in the evidence folder next to the repositories) holds what each did. The stubs
> (`TODO(v2-api)`, `TODO(v2-ui)`) are gone. Shared steps (who sends, who approves, waiting, evidence) are in
> `scripts/e2e/flow.py`.

## 1. Before a live run

1. The stack: `make up` (Aegis and its console).
   **E1, E2, E3 and E5 `--with-incident` cannot run any more:** they need the test kit (a stand-in action endpoint on port
   8099), which was removed in December 2026 with RiteSync's local stack. It is in the Git history (`testkit/`, last in `8c3e996`).
2. A model: add "Qwen 3.6 (DGX Spark)" under AI Models, then link it to each model agent on the
   Agents page (see `STATUS.md`, "Local setup"). Without it Ask Aegis and the commentary cannot answer.
3. The product's side: import the v2 pack once (`make import-pack PRODUCT=RITESYNC ...`: it adds action A08) and set the
   Planning agent's allow-list for RITESYNC (Governance; `PUT /products/RITESYNC/allow-list`) to the pack's actions
   (A01-A06, A08). Without the allow-list the gate answers `action_not_allowed` and the incident only logs.
4. People: the sender of an event can not approve its plan (403 `SELF_APPROVAL`), and whoever gives an instruction on a
   rejection asked for the new plan and can not approve it either. A live run therefore needs three people: the
   **sender** (an Operator, `AEGIS_SENDER_USER` / `AEGIS_SENDER_PASSWORD`), the **reviewer** (an Operator,
   `AEGIS_REVIEWER_USER` / `AEGIS_REVIEWER_PASSWORD`, E2 only) and the **Admin** who approves. Add the two test people
   with `seed-people` (the company directory refuses unknown addresses in the console) and give them a password with
   `POST /people/{id}:reset-password` and the one-time link.
5. Environment variables:

   ```bash
   export AEGIS_URL="http://localhost:8000"          # the backend (BACKEND_PORT)
   export AEGIS_ADMIN_USER="admin@aegis.local"       # default
   export AEGIS_ADMIN_PASSWORD="<the admin password>" # required; never put it in a file in the repo
   export AEGIS_PRODUCT="RITESYNC"                   # default
   export AEGIS_ENVIRONMENT="LOCAL_STACK"            # default: set it to your environment's key
   export AEGIS_SENDER_USER=...  AEGIS_SENDER_PASSWORD=...      # E1-E5: sends the events
   export AEGIS_REVIEWER_USER=... AEGIS_REVIEWER_PASSWORD=...   # E2: rejects with an instruction
   export VERIFY_WINDOW_SECONDS=120   # in the stack's .env: a short quiet window for the run (default 600)
   ```

Facts about the API the scripts rely on:

- Sign in is `POST /api/v1/auth/login` with `{"email", "password"}`. The session cookie is
  `__Host-aegis_session` and is `Secure`. A browser sends it to `http://localhost`; Python's
  cookie jar does not, so `client.py` copies it into a plain cookie on plain http.
- The CSRF token is `data.session.csrf_token` in the login answer; every request that changes
  something sends it as `X-CSRF-Token`.
- An incident's state is its `status` field (`OPEN`, `HELD`, `AWAITING_APPROVAL`, `FAILED`,
  `AWAITING_CODE_FIX`, `RESOLVED`, `CLOSED`, ...), in capitals.
- The console uses hash routes: `http://localhost:8090/#/agents`. A path without `#/` shows the dashboard.

## 2. Datasets (`scripts/e2e/data/`)

`python scripts/e2e/run_eval.py` checks both offline (no model, no API): structure, counts,
every action code and parameter against `backend/packs/ritesync/actions.yaml`, the log fields
against `signals.yaml`, and, for planning cases, the fault catalog's detection patterns
(`packs/ritesync/knowledge/catalog/faults/*.json`): a known-fault case must match its rule, a
case with no rule must match none. Wiring them into `make eval-planning` and an Oversight sanity
run belongs to B4 and B7.

### `planning_cases.jsonl` (12 cases, for B4)

Fields: `id`, `case_type`, `rule` (or `null`), `entity`, `component`, `lines` (the evidence),
`expected_planning` (`outcome`: `plan` | `no_plan` | `code_change_needed` |
`rule_plan_does_not_fit`, `plan`, `parameters`, optional `decision`), `why`, `source`; plus
`instruction` (the person's rejection text) on `instruction_followed` cases and `requires` on
the one case that needs A08.

| case_type | n | Cases |
|---|---|---|
| `known_fault_fits` | 2 | `plan-f01-fit` (F01, A01), `plan-f03-fit` (F03, A01): the rule's own plan |
| `known_fault_does_not_fit` | 2 | `plan-f04-nofit` (the object is still in use), `plan-f20-nofit` (no last good extraction time to rewind to): a person decides |
| `new_anomaly_plan` | 3 | `plan-anomaly-outage-restart` (A08), `plan-anomaly-bip-leftover` (A02), `plan-anomaly-fullrefresh` (A05) |
| `code_change_needed` | 2 | `plan-codechange-syntax`, `plan-codechange-deserialization` |
| `no_plan` | 1 | `plan-noplan-memory` (ORA-04031) |
| `instruction_followed` | 2 | `plan-rejection-follow-rewind` (A04, 24 h), `plan-rejection-follow-orderby` (A06 alone) |

Notes:

- Actions are A01, A02, A04, A05, A06 and A08. A08 (restart a container) is in the catalog
  (`packs/ritesync/knowledge/catalog/actions/A08.json`) and the test kit, but **not yet in
  `actions.yaml`**; B4 adds it with a `service` parameter. It is used in one case only, marked `requires`.
- Known faults always go through Diagnose first (PLAN decision); the cases only describe what Planning answers.
- Log lines follow the JSON shape of RiteSync's DEV lines. `signals.yaml` maps `level`, `service`
  (component), `table` (entity), `requestId`, `event` and `errorCode`; `rootCause` carries the text
  the rules match. The only error code used is `RS-BIP-502` (the detection plan's example); the other cases carry none. The
  `source` field of each case says what is real (error document, `make demo-outage`) and what is synthetic.
- The A08 case uses the real demo-outage incident: rule U01 on entity `map-ritesync-ui`, a probe
  failure, not a log line.

### `oversight_cases.jsonl` (10 decisions, for B7)

Fields: `id`, `decision_type` (`detection`, `gate`, `approval`, `plan`), `decision`, `context`,
`expected_verdict` (`ok` | `concern` | `serious`), `why`. The decisions have the shape of the
real records: a gate decision is `{outcome, check, reason}` as in
`policies/aegis/execution/decide.rego`; an approval is `{state, decided_by, decision_reason}`.
The plan outcome `code_change_needed` (`os-09`) is B4's, not built yet.

Three are bad: `os-02-detect-bad-dismissal` (known fault F01 dismissed as noise, `concern`),
`os-04-plan-wrong-target` (action aimed at another table, `serious`) and
`os-08-approval-contradicts-evidence` (approval says no locks, evidence shows one, `serious`).
The other seven are sound.

## 3. Running

All scripts are in `scripts/e2e/`. Run them from anywhere; `client.py` is imported from the same folder.

```bash
python scripts/e2e/run_eval.py                       # datasets, offline
python scripts/e2e/e5_killswitch.py --dry-run        # any scenario: print the steps, send nothing
python scripts/e2e/run_all.py --dry-run --out ./e2e-results
python scripts/e2e/run_all.py --out ./e2e-live       # live: E1-E8 in order (E5 with its incident, E7 with --generate)
python scripts/e2e/console_walkthrough.py --url http://localhost:8090 --out ./screenshots
```

Results: a dry run never reports `PASS`. A scenario ends with one `RESULT:` line:

- `DRY-RUN OK`: dry run, steps listed, nothing sent.
- `PASS`: live, and every check passed.
- `FAIL`: a check failed.

`run_all.py` writes `results.json` and `results.md` and counts them separately, for example
`0 Passed, 8 Dry-run OK, 0 Blocked, 0 Failed` for a dry run.

Options of the live scenarios: `e5_killswitch.py --with-incident` also sends an F01 event while the
switch is on and checks the incident is `HELD` and evaluated again after the release (it sends a
real event, so it is opt-in, and it follows the release to the action). `e7_assistant_and_agents.py --generate`
also writes a new commentary and a shift report (model calls). `e8_upgrade.py --expect-incidents N
--snapshot file.json --docker` for the upgrade checks. Playwright needs `pip install playwright`
and `playwright install chromium`.

## 4. What each scenario proves

| Scenario | Proves | State |
|---|---|---|
| **E1** | Known fault: event, Diagnose, Planning, approval, action, Verify, resolved, fix record approved into the KB. Needs a second person to approve (the sender of the event cannot: 403 `SELF_APPROVAL`, `approval_service.py`). | Live |
| **E2** | New anomaly: Planning proposes, a person rejects with an instruction, Planning re-plans following it, approve, action. | Live |
| **E3** | A fix that does not work (test kit `make testkit-mode MODE=no_effect`): Verify fails, one retry through Diagnose, a second failure goes to `FAILED` and waits for people. | Live |
| **E4** | A fault whose answer is a code change: the incident is `AWAITING_CODE_FIX` with the note. | Live |
| **E5** | Kill switch on, read back, off, read back; the run fails if the switch is left on. With `--with-incident`: the incident is `HELD` (gate check 1) and evaluated again after the release. | Live |
| **E6** | Oversight reviews every decision of E1 to E5 and flags the seeded bad ones; Audit writes a report. | Live |
| **E7** | Seven agents on the registry (`detect`, `diagnose`, `planning`, `verify`, `oversight`, `audit`, `assistant`; `coding` may also be listed), run counts, an Ask Aegis turn that adds an Assistant run, commentary and shift reports. | Live |
| **E8** | A database from `main` upgrades (migrations 0051 to 0053) and the old data still reads: seven agents, no old agent key, every incident's detail, timeline and decisions answer 200, count unchanged, `alembic current` at the head. The rebuild and the database steps are a manual checklist printed by the script. | Live |

## 5. Notes from the live run

- **E3**: the test kit's table actions are simulated, so "the fix did not work" is shown by the fault appearing again: the
  script sends the same F01 event again during the quiet window (a repeat of the rule fails the window early). With the
  real outage (`make demo-outage`, A08 service=ui) and `MODE=no_effect` the probe check fails by itself.
- **E5**: with `--with-incident` the release is followed to the end (approval, action, Verify opens), so the incident is
  left RESOLVED rather than HELD.
- **E6** reads the incident ids that E1 to E5 left in the state file (`AEGIS_E2E_STATE`, default a file in the temp
  folder; `run_all.py` puts it in its output folder), so run them first. The reviews take a while: one model call each.
- Stubs are gone: nothing in `scripts/e2e` answers `BLOCKED` any more.
