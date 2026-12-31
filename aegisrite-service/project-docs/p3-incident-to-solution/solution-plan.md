# Phase 3 — Solution and Approval Plan (Sprints 3 and 4)

**Status:** Approved 15 Oct 2026, with G21, G28 and G29 answered and G36 (solution chat) added the same day. Decisions G21–G36 are in `project-management/decision-log.md`.
**Source:** *Aegis — POC Phase 1 Plan: Incident to Approved Solution* (13 Oct 2026), sections 7 to 9: stories P3-01 to P3-07 and P4-01 to P4-08, and acceptance criteria AC6 to AC9.
**Follows:** [detection-plan.md](detection-plan.md). Sprints 1 and 2 are built: stories 01 to 18.
**Branch:** `phase-3-detection`.

---

## 1. What ships

Every incident gets a **solution**, and a person approves or rejects it on one page. The solution has two parts:

- **Proposed action:** deterministic, taken from the fault's catalog entry, with the exact call it would make, the precondition result, and how it will be verified.
- **AI explanation:** the likely cause, the steps, risks and confidence, grounded in RiteSync's own knowledge with citations.

Your decisions G18 and G19 shape the rest:
- **The approver chooses who acts.** They either approve and let Aegis run the workaround (through the gate and executor, against the mock), or carry it out themselves and record that.
- **Unknown problems get a solution too.** When no catalog fault fits, the agent proposes its own steps, marked as not from the catalog, and never proposes an action unless one on the allowed list clearly fits.

### Demo, on DEV (adapted from the source plan's script)

1. Sign in as an Operator. The open-incidents list is empty.
2. Replay a recorded fault, for example the document's BIP session failure (F03). Within a minute the incident opens with its Detection and Evidence panels.
3. **Within two minutes**, the incident shows:
   - the **Proposed action** (re-queue the table, with its exact call and precondition result);
   - the **Suggested solution** (cause, steps, confidence, citations to the runbook and a past incident). Opening a citation shows its source.
4. Replay a pattern no rule describes. An Unclassified incident opens, showing likely causes, next checks and "no recommended action".
5. Replay a harmless pattern. Nothing opens; the Dismissals page shows why.
6. Try to approve as the person who asked for the action: refused. Sign in as someone else and approve with a reason and step-up sign-in.
7. The action runs on the mock and verifies; the incident resolves.
8. On another incident, choose "I'll do it myself", carry out the steps, and record it. The incident closes with a manual resolution.
9. Open the audit trail: every step is there, and the chain verifies.
10. Stop the model and replay the fault again. The incident still opens, with the catalog's workaround, and the AI panel says "unavailable".

## 2. Done when

| Criterion | What this plan delivers |
|---|---|
| **AC6** | Within **2 minutes** a known-fault incident shows a proposed action with its exact preview and precondition result |
| **AC7** | The AI explanation has **at least 2 valid citations** and a confidence score; the recommended action matches the fault's action in **at least 90%** of evaluation cases |
| **AC8** | A suggestion naming an action outside the allowed list is **rejected and never shown** (a negative test in CI) |
| **AC9** | An approver who isn't the requester approves or rejects with a reason and step-up sign-in; the decision appears in the console |
| AC10 (rest) | Solution, approval and execution entries are in the ledger, and the chain verifies |
| Sprint 4 exit | All eleven criteria pass on the RiteSync test environment for a week |

**AC2** still needs RiteSync's errors to reach Aegis. That is the `RITE_MASTER_SYNC` source (G20), which you've deferred. It doesn't block this plan: replays cover the demo.

## 3. Where we start

| Exists | From |
|---|---|
| Rule → proposal → gate → approval → executor → verification, for A01 against the mock, with signed single-use tokens and one live action per entity | Phase 2 |
| Approve or reject with a reason; step-up sign-in; nobody in `barred` may decide (no self-approval); expiry and escalation | Phase 2 |
| Approver roles: Admin, Operator, On-Call | Phase 2 (decision E7) |
| The Detection agent's first-cut solution on every incident (catalog workaround or its own), stored in the incident's diagnostic pack | Story 12 |
| Knowledge tools: kb search and similar incidents, with a catalog and Postgres fallback | Story 18 |
| LLM gateway: redaction, quoted data, schema, one repair, breaker, prompts in prompt files | Stories 09, 12, 14 |
| Catalog actions A01–A15 and HUMAN described in kb; only **A01** in the backend's `actions.yaml`, and only A01 in the mock | Phase 2, packs |

**The gaps:**
- the actions the document's workarounds need;
- the solution step that writes the explanation with citations;
- seeded knowledge;
- a solution evaluation;
- the approval page that shows it all.

## 4. Decisions for approval

| # | Decision | Recommendation | Why |
|---|---|---|---|
| **G21** | Solution step's shape | **Approved 15 Oct: LangGraph**, because the POC grows into the product. The solution step is **one graph with a branch**:<br/>• a known fault with knowledge takes the straight path (gather, draft from the passages);<br/>• an unknown anomaly, or nothing relevant in kb, takes an **investigation loop**: log window, metrics, similar incidents by text, check a likely cause, then draft. At most 6 tool steps and 90 s.<br/><br/>The chat (G36) enters the same graph at the loop. Three conditions:<br/>• the graph runs **inside a Temporal activity**, and Temporal keeps durability, human waits and retries (LangGraph's checkpointer isn't used);<br/>• every model call goes **through the LLM gateway**, wrapped as the graph's model (redaction, quoted data, schema, breaker, prompt files, tracing);<br/>• **validation (G26) runs outside the graph**, on what it returns.<br/><br/>`langgraph` and `langchain-core` are pinned to exact versions. The Detection agent stays plain code for now and can move onto LangGraph later. | Product owner: "do B because POC only will be extended into product as well". |
| **G22** | One fault, several steps | A catalog fault maps to an **ordered action plan**. For example, F04 is A02 (remove the leftover data model) then A03 (initial load). One approval covers the whole plan. Each step runs as its own ActionWorkflow, in order, and the plan stops at the first failure. | The document's workarounds are often two steps. One approval keeps the approver's decision about the whole fix. |
| **G23** | Which actions each document fault proposes | See §5. A02–A06 join the backend's catalog and the mock. F21 (duplicates by ROW_ID) proposes **no action**: the document says it needs a manual decision. | Taken from RiteSync's error document and the catalog runbooks R1–R7. **RiteSync to confirm.** |
| **G24** | Where the solution lives | A new table, `incident_solutions`: one row per draft, the latest shown. It holds cause, steps, risks, confidence, citations, the recommended plan, source (`agent`, `catalog`, `unavailable`), and validation results. The Detection agent's first-cut solution stays as the "first answer" until the solution step's is ready. | Drafts are kept, so a rejected or edited one is still auditable, and feedback can refer to the exact draft. |
| **G25** | When the solution step runs | When an incident opens as **Open**, or a Suspected one is **confirmed**. It runs beside the remediation proposal, as `SolutionWorkflow` on its own queue `<product>.solutions`, so a slow model never delays incidents or approvals. Budget: **90 s**, inside AC6's 2 minutes. | It mirrors the Detection workflow. A Suspected incident gets no solution until someone confirms it is real (G10). |
| **G26** | Validation before anything is shown | The draft is checked for five things:<br/>• the schema;<br/>• **the recommended actions are only from the allowed list**: the fault's own plan, or for an unknown anomaly the catalog actions its tier allows;<br/>• **every citation is a passage actually retrieved**;<br/>• at least 2 citations for a known fault, otherwise it's marked "thin evidence";<br/>• redaction finds nothing sensitive.<br/><br/>A draft that fails is retried once with the error, then **rejected and never shown**. It's stored with `rejected=true` and a `SOLUTION_REJECTED` block (AC8). | AC7 and AC8, and the source plan's "no recommendation when evidence is thin". |
| **G27** | Model down | The incident shows the catalog's workaround and plan, marked **"AI explanation unavailable"**. The proposed action still comes from the catalog, so AC6 holds with the model off. | Demo step 10. The deterministic part never depends on the model. |
| **G28** | What a rejection does | **Approved 15 Oct:** rejecting keeps the incident open, with the reason. Today a rejection closes it (`approval_rejected`); that changes. After a rejection the person can **talk it through with the agent** (G36), ask for another proposal, do it themselves, or close it. | Product owner: "keep the incident open and have an option for the user to chat with the agent to get inputs from the user and prepare a solution accordingly". |
| **G29** | Who approves | **Approved 15 Oct.** Every signed-in role may approve for now: Admin, Operator, On-Call, SecOps and CodeOwner. Step-up sign-in is still required, and the requester still can't approve. Narrowing it later is one setting. | You said "let everyone have access" for now. Today SecOps and CodeOwner can't. |
| **G30** | Who "the requester" is | The person who **caused the proposal**: the one who confirmed a Suspected incident, asked for a new proposal, or injected the fault through the API. They can't approve it. A proposal the system made on its own has no person as requester, so anyone eligible may approve it. | The source plan's AC9, "an approver (not the requester)". Today `barred` holds the requester and whoever raised the incident; this keeps that and names the cases. |
| **G31** | "I'll do it myself" | Beside Approve and Reject, an approver can choose **Do it myself**. The steps stay on the page; when done they press **Done**, with a note. The incident then closes with resolution `manual` and the note. That categorises it, so it is eligible as fix knowledge (decision D5). | Your G18: the person may carry out the workaround or let the agent. |
| **G32** | Feedback on the suggestion | **Accept, Edit or Reject** on the Suggested solution, with an optional note. An edit keeps the person's text beside the draft. Feedback goes to `solution_feedback` and is exported to the solution evaluation set, like dismissal reviews. | The source plan's P4-01 "accept / edit / reject feedback", and it grows the evaluation set from real use. |
| **G33** | A01's load type | The document says to re-queue as IntialLoad or IncrementalLoad depending on ATTRIBUTE9 in `RITE_MASTER_SYNC`. Aegis can't read that table yet (G20). So A01's preview says **"with the table's configured load type"**, and the mock (later RiteSync) chooses. When the database source arrives, the preview names the load type. | Keeps the deferred source out of the critical path. |
| **G34** | Mock endpoints | The RiteSync actions mock gains A02–A06, with the same contract, signing and preconditions as A01, plus a few failure cases for tests. Real RiteSync endpoints stay out of Phase 1. | The source plan's P3-01 and its "actions only against the mock". |
| **G36** | Solution chat | On any open incident with a solution, a person can **chat with the agent** (for example: "this table is a full-refresh table", "it started after Tuesday's patch", "we can't reload today"). The agent:<br/>• takes those inputs, may ask a question back, and may look things up with read-only tools (kb search, similar incidents, the evidence, the catalog);<br/>• **prepares a new solution version** when it has enough.<br/><br/>Every version goes through the same validation (G26): allowed actions only, real citations. A new plan needs a new approval. The chat can't run anything. Messages are redacted and audited, and the person's inputs are kept with the version they shaped. Each turn is capped at 5 tool steps and 60 s. | G28's "chat with the agent to get inputs from the user and prepare a solution accordingly". |
| **G37** | Many applications, not one | Aegis monitors **several applications' logs**, not only RiteSync's (product owner, 15 Oct). Each application is a product with its own:<br/>• registry entry and environments;<br/>• `.env` log sources (`SIGNAL_PRODUCTS` and its own environment list);<br/>• pack: rules, actions, log mapping, vocabulary, evaluation sets;<br/>• Kafka topics and Core task queues;<br/>• knowledge scope and agent controls.<br/><br/>Story 34 removes what still assumes RiteSync:<br/>• detection events must name their product (no default);<br/>• replay records under the product given;<br/>• the weekly review samples per product;<br/>• kb's vocabulary is per product;<br/>• commands need `--product` / `PRODUCT=`.<br/><br/>It also writes the "add an application" runbook. | Built per product from the start, but with RiteSync defaults left in a few places. |
| **G35** | Metrics | New metrics:<br/>• `aegis_solution_seconds` (incident open to solution shown);<br/>• `aegis_solution_citations_valid_ratio`;<br/>• `aegis_solution_rejected_total{reason}`;<br/>• `aegis_approvals_decided_total{decision}`.<br/><br/>A Grafana dashboard covers the one-week run: detection time, agent precision from the shadow week, solution time, citation validity and approval decisions. | P4-07. Grafana is already in the stack (`docker/observability`). |

## 5. Actions for the document's faults (P3-01, G22, G23)

| Fault | Workaround (document) | Proposed plan | Tier | Precondition shown | Verified by |
|---|---|---|---|---|---|
| F01 502 Bad Gateway | Re-queue: IntialLoad if FULL REFRESH (ATTRIBUTE9), else IncrementalLoad | **A01** re-queue, configured load type (G33) | auto | The table isn't already running | The next run succeeds |
| F03 Invalid BIPSessionToken | Re-queue with its current load type | **A01** | auto | Same as A01 | Same as A01 |
| F04 `.xdm` already exists | Delete the table's files in the ConverRite catalog folder, then initial load | **A02** remove leftover BIP object (the `.xdm` path from the line) → **A03** initial load | auto (approval for tables over 1 M rows, per R3) | The object exists and belongs to this request | The object is gone; the load succeeds |
| F05 WMS CSV 404 | Re-queue as IncrementalLoad | **A01** with `load_type=IncrementalLoad` | auto | Same as A01 | Same as A01 |
| F19 Incorrect syntax near ',' | Fix ORDER_BY (ROW_ID or primary key); without either set ATTRIBUTE9 to FULLREFRESH; then initial load | **A06** set ORDER_BY → **A03**, or **A05** set full refresh → **A03** when the table has no key | approve | The table's key columns, read by the mock | The load succeeds |
| F20 Duplicates by primary key | Rewind EXTRACTION_TIME about 2 days, IncrementalLoad at current GMT | **A04** rewind watermark (to the last good point minus a margin, at most 2 days) | approve | The duplicates are by primary key | No duplicates on the next run |
| F21 Duplicates by ROW_ID | "We need to take the manual decision" | **No action**: steps for a person (HUMAN) | human | — | — |
| F10 Report incremental issue | "Need some change in the code" | **No action**: routed to the owner | human | — | — |
| U01 / U02 unknown | — | An allowed action only if it clearly fits, always for approval; otherwise "no recommended action" | investigate | — | — |

Each action in the backend's `actions.yaml` gets:
- a **parameters schema**;
- a **preview template**, the exact call shown on the approval;
- its **precondition** and **verification** wording;
- the **affected systems**.

The mock implements each one.

## 6. Knowledge (P3-02)

- **Runbooks:** the document's seven errors and workarounds are already runbooks R1–R7 in `packs/ritesync/knowledge/runbooks/`. Add each customer sheet's comments (ORDER_BY checks, the Attribute2 alternative for duplicates) where they are missing.
- **Rule and action pages:** the catalog JSON already serves; add the new actions' descriptions, preconditions and verification.
- **Past incidents:** **10–20 records** in `fix_history`, so similar-incident search has something to find.
  - Until RiteSync gives real history, seed them from the document's examples, such as STALLION_PROD request 1946 and the `2404_0.xdm` object, **plainly marked "seeded from the error document"**.
  - `make kb-load` indexes them with the pack.
- **Acceptance:** every POC fault has at least 2 relevant passages (checked by a test against the catalog fallback, and by kb's golden questions in `--eval`).

## 7. The solution step (P3-03 to P3-06, G21, G24 to G27)

1. **Proposal (P3-03):** unchanged path, extended to plans. When the incident opens, the remediation agent maps the fault to its plan, fills parameters from the evidence (table, `.xdm` path, request id), asks the gate, and in Supervised mode opens one approval for the plan. Target: within **10 s** of the incident opening.
2. **Context:**
   - the incident and its evidence;
   - the Detection decision and its first-cut solution;
   - the plan and its preview;
   - the knowledge tools: kb passages (runbooks, catalog) and similar past incidents, top 3 with the reason for each.
3. **Draft:** one structured call through the gateway (`solution.draft`, prompts in `app/prompts/solution/`). Its schema holds:
   - `cause`;
   - `steps[]`;
   - `risks[]`;
   - `recommended_actions[]`, codes from the allowed list only;
   - `confidence`;
   - `citations[]`, each the id of a retrieved passage.
4. **Validate (G26):** if it fails, it's retried once with the error, then rejected and never shown.
5. **Store and show:** an `incident_solutions` row, a `SOLUTION_PROPOSED` block, and a timeline entry. The incident page swaps the first answer for it.
6. **Unknown anomaly (P3-05):** the same path with a different prompt. It produces:
   - a timeline of the evidence;
   - likely causes, each with its evidence lines;
   - similar incidents by text;
   - the checks a person should run next;
   - an action only if one clearly fits, always for approval. Otherwise "no recommended action", and the incident routes to the component's owner.
7. **Model down (G27):** the catalog workaround and plan, marked "AI explanation unavailable".

## 8. Solution evaluation (P3-07)

- **Set:** `packs/ritesync/eval/solution.jsonl`, 15–20 cases built from the replay fixtures and the detection seed set, unknown anomalies included. Each case gives the incident (fault, entity, evidence) and the expected action plan, or none.
- **Measures:**
  - the recommended action matches the fault's plan in at least 90% of known-fault cases;
  - citation validity is 100% (every cited id was retrieved);
  - at least 2 citations per known fault;
  - faithfulness: every cause is backed by a cited passage or an evidence line, scored by a second model call (the judge) on the real endpoint, and skipped on the stub.
- **`make eval-solution`**, with `--offline` like the detection evaluation. The AC8 negative tests (a draft naming A99, or a catalog action outside the tier) run in CI on every push.

## 9. Approval experience (P4-01 to P4-04)

**Incident page, top to bottom:**
1. **Detection:** classification, confidence, reasoning, who decided; built.
2. **Evidence:** built.
3. **Similar incidents:** top 3, each with its reason, linking to its record.
4. **Suggested solution:**
   - cause, steps, risks, confidence;
   - citations that open their source passage;
   - Accept, Edit or Reject feedback (G32).
5. **Proposed action:** the plan, each step's exact call, the precondition result, and how it's verified.
6. **Decision:** Approve, Reject (reason required) or Do it myself (G31). Step-up sign-in applies; the requester sees why they can't decide.
7. **Talk it through (G36):** the chat with the agent, beside the solution. Each new version it prepares replaces the shown one, and its plan needs a new approval.

**Approvals list (P4-03):**
- priority, fault or "unclassified", entity, the solution's one-line summary, and age;
- filters by priority and fault;
- **Suspected incidents are listed separately**, with Confirm and Dismiss.

**After the decision (P4-04):**
- **Approve:** runs the plan step by step on the mock through the gate, and verifies. A success resolves the incident; a failure leaves it for people.
- **Reject:** keeps the incident open with the reason (G28).
- **Do it myself:** closes it with a manual resolution once Done is pressed.

## 10. Audit, sign-in, the one-week run and the demo (P4-05 to P4-08)

- **Audit completeness (P4-05):** a test walks one replayed incident and checks the ledger has every step, in order, and that the chain verifies:

  CANDIDATE_RAISED → DETECTION_DECIDED → INCIDENT_DETECTED → SOLUTION_PROPOSED → APPROVAL_REQUESTED → APPROVAL_DECIDED → ACTION_STARTED → ACTION_SUCCEEDED → INCIDENT_RESOLVED
- **Sign-in (P4-06):** the backend's Entra flow, already built, against the real tenant once IT registers the app (D3). Roles come from groups and drive which buttons appear. A denied action returns 403 and is audited. Until D3, development sign-in on internal runs only.
- **One-week run (P4-07):** the stack on DEV with `DETECTION_AGENT_MODE=live` (the shadow week doubles as part of it), the Grafana dashboard (G35), and a fix list of issues found.
- **Demo (P4-08):** the script in §1, rehearsed with the RiteSync team, and the fix list closed.

## 11. Data model changes (migrations 0019 onward)

| Change | Detail |
|---|---|
| `incident_solutions` | incident id, version, source (agent, catalog, unavailable), cause, steps, risks, confidence, citations (JSON), recommended plan (codes and parameters), validation results, `rejected`, model, latency, created_at |
| `solution_feedback` | solution id, verdict (accept, edit, reject), edited text, note, by, at |
| `solution_messages` | incident id, solution version it led to, role (person, agent), text (redacted), tool calls (names and digests), by, at (G36) |
| `rules.action_plan` | An ordered list of `{action, parameters}`, synced from the catalog fault's new `actions` list. The existing single `action` stays readable. |
| Approvals | Hold the plan, not one action. A rejection leaves the incident open (G28): a new close behaviour, no state change. |
| Action catalog | A02–A06 in `actions.yaml`, with preview templates. The pack version is bumped. |
| Incidents | Close reason `manual_fix` and resolution type `manual` for "Do it myself" (G31). |

## 12. Stories and order

Numbers continue from story 18. Sizes are the source plan's points.

| # | Story (source id) | Pts | Depends on | Waits on |
|---|---|---|---|---|
| 19 | P3-01 Action catalog for the document's faults: A02–A06 with previews, preconditions, verification; mock endpoints; ordered plans (G22, G23, G34) | 5 | — | RiteSync confirms §5 |
| 20 | P3-02 Seed knowledge: runbook additions, action pages, 10–20 past incidents marked as seeded | 3 | 18 | RiteSync's real history (optional) |
| 21 | P3-03 Rule to proposed plan with parameters from the evidence; one approval per plan, within 10 s | 3 | 19 | — |
| 22 | P3-04 Solution step for known faults: the LangGraph solution graph (straight path), validation, `incident_solutions`, `SolutionWorkflow` (G21, G24 to G27) | 8 | 18, 20, 21 | D4 for the real model; stub until then |
| 23 | P3-05 Unknown-anomaly solution: the graph's investigation loop | 5 | 22 | — |
| 24 | P3-06 Similar past incidents panel: top 3 with reasons | 3 | 18, 20 | — |
| 25 | P3-07 Solution evaluation set and `make eval-solution`, with the AC8 negative tests | 2 | 22 | D4 for the judge |
| | **Sprint 3 exit:** for every POC fault the incident shows a proposed action with its preview, and an AI explanation with citations, within 2 minutes | **29** | | |
| 26 | P4-01 Incident page layout: Similar incidents, Suggested solution with feedback, Proposed action, Decision (G32) | 5 | 22, 24 | — |
| 27 | P4-02 Approve or reject the plan with a reason and step-up; requester refused clearly; all roles approve (G29), requester per G30; rejection keeps it open (G28) | 3 | 21 | — |
| 27a | New: solution chat. The person talks it through with the agent, which asks back, looks things up and prepares a new validated solution version (G36) | 5 | 22, 27 | D4 for the real model; stub until then |
| 28 | P4-03 Approvals list with solution summary and filters; Suspected incidents listed separately | 2 | 26 | — |
| 29 | P4-04 After the decision: the plan runs on the mock and verifies; Do it myself (G31); feedback stored | 3 | 19, 27 | — |
| 30 | P4-05 Audit completeness test, from signal to resolution | 2 | 29 | — |
| 31 | P4-06 Sign-in with the real Entra tenant | 3 | — | D3 (IT) |
| 32 | P4-07 One-week run on DEV with the Grafana dashboard (G35) and a fix list | 3 | all | D4, the stack on DEV |
| 33 | P4-08 Demo script, walkthrough with RiteSync, fix list closed | 2 | 32 | RiteSync's time |
| | **Sprint 4 exit:** all eleven criteria pass on the test environment | **28** | | |
| 34 | Many applications (G37): no RiteSync defaults (event product required, replay per product, review sampled per product, kb vocabulary per product, `--product` required), plus the "add an application" runbook and a test with a second product | 3 | — | — |
| later | The `RITE_MASTER_SYNC` database source (G20) | — | — | Your go-ahead; RiteSync access |

**Can start now, without anyone:** 34 (do it first: it's small and everything after builds on it), 19 (from the document, before RiteSync confirms), 20 (seeded history), 21, 22 and 23 on the stub, 24, 25 except the judge, 26 to 30.

## 13. Questions

**For you:**
1. ~~G28~~: answered 15 Oct. Keep it open, and add the solution chat (G36).
2. ~~G29~~: answered 15 Oct. Yes, all five roles.
3. ~~G21~~: answered 15 Oct. LangGraph for the solution step and the chat, inside Temporal activities, model calls through the gateway, validation outside.

**For RiteSync:**
4. Is the action mapping in §5 right? In particular:
   - F19: ORDER_BY versus full refresh;
   - F20: how far back to rewind;
   - F21: is it always manual?
5. Do you have **10–20 real past incidents** (error, table, what was done, outcome) to seed instead of the document's examples?
6. For F04: can the leftover `.xdm` always be removed by its path from the error line, and does the "over 1 million rows" approval rule (R3) still hold?

**Others:**
7. **IT (D3):** when will the Entra app registration be ready?
8. **Infrastructure (D4):** when will the model endpoint be ready? The judge in story 25 and the one-week run need it.

## 14. Out of scope

As the source plan says:
- Teams approvals;
- coding-agent hand-off;
- autonomous mode;
- any action on a real RiteSync endpoint;
- the rule writer, which turns resolved unknown anomalies into new rules;
- the `RITE_MASTER_SYNC` source, deferred by you.
