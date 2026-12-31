# Aegis Agents: Design and Delivery Plan

**Status:** Proposed, 11 Oct 2026. The code-fix order (code → QA → review → people merge → QA) is confirmed; everything else needs sign-off.
**Extends:** Aegis Business Requirements Document, Technical Requirements Document, and Architecture Document (all 8 Oct 2026), in particular Architecture section 4 (agent orchestration framework).
**Scope:** the agent part of Aegis. That covers the remediation, AI, oversight and coding agents, plus two new agents: a **QA agent** and a **Code Reviewer**.

---

## 1. Summary

Aegis adds two agents to the code-fix path:

- a **QA agent**, which tests every fix after coding and checks the merged build again after merge;
- a **Code Reviewer**, which reviews every merge request (MR) before people merge it.

The code-fix order is:

```
code → QA → review → people merge → QA
```

Temporal stays the only coordinator; agents never call each other. The coding agent stays external and only opens merge requests; only people merge.

Delivery is split into **12 phases (P0 to P11)**. Each phase ships one feature people can use. **Every phase builds only on earlier phases**, and anything needed from outside the team is arranged one phase ahead.

---

## 2. Agent orchestration framework

```mermaid
flowchart TB
    subgraph CP["Control plane (managed in the UI, four-eyes to loosen)"]
        REG["Agent registry<br/>identities, scopes, 6 agents"]
        CTL["Agent controls<br/>pause, limits, shadow"]
        POL["Policy bundles<br/>OPA: RBAC, gate, fix rules"]
        TOOLS["Tool registry<br/>read-only, MCP"]
        PM["Prompts, models<br/>versioned, approved"]
    end

    TRG["Triggers<br/>detections, schedules, commands, verdicts"] --> TMP
    CP -->|"policies, limits, allow-lists pushed within 10 s"| TMP
    TMP["Temporal (orchestrator)<br/>Fix request: code → QA → review → people merge → QA"] --> GATE["Decision gate<br/>OPA, checked twice before every change"]

    subgraph MODEL["Use a model"]
        AI["AI agent<br/>bounded, read-only"]
        QA["QA agent (new)<br/>after code and after merge"]
        REV["Code Reviewer (new)<br/>reviews, never approves"]
    end

    TMP --> AI & QA & REV
    MODEL -->|"every output"| OV["Oversight agent<br/>no model, checks every output"]
    OV -->|"verdicts"| TRG
    OV --> AUD["Audit ledger<br/>chain verified hourly"]
    AI & QA & REV --> LLM["LLM gateway + RAG<br/>DGX models, pgvector"]
    TMP -->|"run tests"| RUN["Test runner (new)<br/>sandbox, no network or secrets"]
    TMP <-->|"hand-off, MR status"| COD["Coding agent (external)<br/>MRs only, never merges"]
    COD --> GIT[("Jira and Git")]
    GATE --> REM["Remediation agent<br/>allow-listed actions"]
    REM --> ACT[("Product actions<br/>signed single-use call")]

    classDef new fill:#E5EDFB,stroke:#2F6FD0,stroke-width:2px
    class QA,REV,RUN new
```

### What changes from the Architecture document

- **Two new agents, the QA agent and the Code Reviewer.** Like the AI agent, they read and propose but never change anything themselves. The agent registry grows from 4 agents to 6.
- **One new block that is not an agent: the test runner.** It is a sandbox with no network or secrets where the fix workflow runs tests.
- **New steps in the fix-request workflow.**
  - After each coding round, QA runs and then review. Failures in either send rework to the coding agent, and the two share a budget of 3 coding rounds.
  - After people merge, QA checks the merged build again before release.
- **Fix rules in the policy bundles.** They cover dispatch, rework, ready for review and escalate, and sit alongside the existing action gate.

### The two new agents

| Property | QA agent | Code Reviewer |
|---|---|---|
| Identity | Entra workload identity `aegis-qa` | Entra workload identity `aegis-review` |
| Triggered by | Fix workflow: after each coding round (test the fix), and after people merge (check the merged build) | Fix workflow, after QA passes |
| Inputs | Diagnostic pack, the diff, similar past fixes, code index. After merge, also the merged build and the fault's scenario from the product pack | The diff and the code around it, diagnostic pack, QA results, the repository's own guidelines |
| Tools | Read-only code index and MCP tools. The fix workflow runs its tests in the test runner | Read-only code index; security, secret and dependency scanners |
| Output | Tests and post-merge checks, as proposals. Fixed rules turn their results into pass or fail, with a failure report | Findings with severity, file, line and suggested fix, plus a verdict |
| Autonomy (max) | Level 1: proposes tests. Pass or fail comes from fixed rules, and it never reverts anything | Level 2: can request changes, never approves or merges |
| Guardrails | Writes only under test paths; no network or sleep calls in tests; caps on tool calls, tokens and time; oversight check | Scanner blockers the model can't override; text in the MR treated as data; comment-only account |
| Human checkpoint | Code owners see QA results before merging. After merge, people decide whether to revert or ask for a new fix | Code owners review and merge |

---

## 3. How the agents interact

The fix workflow owns the fix request and is the only coordinator; this is hub and spoke, as in the Architecture document's F23 example. The one exception is that AI output goes to the oversight agent before the workflow uses it.

```mermaid
sequenceDiagram
    autonumber
    participant D as Detection
    participant P as People
    participant W as Fix workflow (Temporal)
    participant R as Test runner
    participant Q as QA agent
    participant O as Oversight agent
    participant CR as Code Reviewer
    participant C as Coding agent (external)

    D->>W: Incident with root cause in code
    P->>W: Request code fix with a reason
    W->>P: Approve the hand-off?
    P->>W: Approved by a second person
    W->>C: Jira ticket with diagnostic pack
    loop Up to 3 coding rounds
        C->>W: Draft MR opened or updated (webhook)
        W->>Q: Test the fix
        Q->>O: Proposed tests
        O->>W: Accepted
        W->>R: Run QA tests on old code and on the MR, plus the MR's tests
        R->>W: Results, fixed rules decide
        W->>CR: Review the MR (only if QA passed)
        CR->>O: Findings
        O->>W: Accepted, posted on the MR
        opt QA failed, or a Blocker or Major finding
            W-->>C: Rework with failure report or findings
        end
    end
    W->>P: MR ready for review
    P->>W: Approved and merged (webhook)
    W->>Q: Post-merge checks
    Q->>O: Proposed checks
    O->>W: Accepted
    W->>R: Run on the merged build in a test environment
    R->>W: Results
    opt Post-merge checks fail
        W-->>P: Alert, revert or ask for a new fix
    end
    W->>W: Watch after release (7+ days), then resolve and write fix history
    opt Rule fires again
        D-->>W: Reopen as regression
    end
```

Steps, matching the numbers in the diagram:

1. Detection matches a rule, and the diagnosis points to code or configuration, so no allow-listed action can fix it.
2. A person asks for a code fix and gives a reason, which starts the fix workflow.
3. The workflow asks a second person to approve the hand-off.
4. The approver approves.
5. The workflow hands off to the coding agent through a Jira ticket carrying the diagnostic pack.
6. The coding agent writes the fix and opens a Draft MR; the Git webhook signals the workflow.
7. The workflow asks the QA agent to test the fix, using the diagnostic pack and the diff.
8. The QA agent publishes its tests for oversight.
9. The oversight agent accepts them.
10. The test runner runs the QA tests on the old code and on the MR, along with the MR's own tests.
11. Fixed rules decide the result. The QA tests must fail on the old code and pass on the MR, and CI, scope and coverage must pass.
12. If QA passed, the workflow asks the Code Reviewer to review the MR.
13. The reviewer publishes its findings for oversight.
14. The oversight agent accepts them, and the workflow posts them on the MR as comments, a label and a required check.
15. Only if QA or review failed: rework goes to the coding agent and the loop restarts at step 6. After 3 coding rounds, people take over.
16. The workflow tells the code owners the MR is ready.
17. Code owners approve and merge in GitLab. AI verdicts never count as approval.
18. The workflow asks the QA agent for post-merge checks.
19. The QA agent publishes the checks for oversight.
20. The oversight agent accepts them.
21. The test runner runs the checks on the merged build in a test environment: acceptance and regression tests, plus a replay of the fault's scenario.
22. The runner returns the results.
23. Only if the post-merge checks fail: people decide whether to revert or ask for a new fix. Aegis never reverts on its own.
24. After the production release, the workflow watches the rule for at least 7 days (longer for rare faults), then resolves the incident and writes the fix-history record.
25. Only if the rule fires again: the incident reopens as a regression linked to the MR.

---

## 4. What the checks look at

Every check runs its rule-based steps first. The model only adds judgement on top and can never overrule a rule-based failure.

The reviewer looks hard for fixes that only hide the symptom. Aegis's success test is "the rule stops firing", and a quieter log line would also pass it.

### QA agent, after coding

Checks run in this order; the first failure decides.

1. **Scope.** No protected paths, CI config or dependency files touched; at most 400 changed lines.
2. **Sandbox run.** The build passes, and the MR's own tests, regression suite and unit suite pass.
3. **Tests prove the fix.** QA's tests fail on the old code and pass on the MR.
4. **Regression test included.** The MR contains a test for this fault. If it doesn't, QA's test goes back with the rework request.
5. **Flakiness.** The fault's tests are rerun 3 times.
6. **GitLab CI.** Green on the latest commit, as a second opinion.
7. **Coverage.** At least 80% of changed lines are covered (proposed threshold).
8. **Adequacy (model).** Do the tests cover every acceptance criterion? Gaps go to the reviewer; this check never fails the gate on its own.

Outcomes:
- Pass: goes to the reviewer.
- Code failure: rework.
- Environment or flaky failure: goes to people.

### Code Reviewer, at the merge request

1. **Scanners.** Static analysis, secret scan, dependency scan. Any high-severity hit is a Blocker.
2. **Model review.** Reads the diff, the code around it, the diagnostic pack and the QA results, and asks:
   - Does it fix the root cause, or hide the symptom (swallowed exception, quieter logging, removed check, looser threshold)?
   - Is it correct, including error paths?
   - Does it avoid deleting target data or moving watermarks?
   - Are APIs and schemas still compatible, with migrations included?
   - Are input handling, auth and logging safe?
   - Does it change anything unrelated to the incident?
3. **Verdict rule.** Changes are requested for a scanner Blocker, or for a model Blocker or Major finding at confidence 0.7 or higher. Otherwise the change passes. Text inside the MR can't change this rule.

Findings appear as MR comments, a label and a required check. The reviewer never approves.

### QA agent, after merge

1. **Merged build.** Deployed to a test environment (staging, or LOCAL_STACK for RiteSync).
2. **Acceptance and regression.** QA's tests and the full suite are rerun on the merged code. This catches clashes with other changes merged in the meantime.
3. **Scenario replay.** The product pack's scenario for this fault is injected, and the rule must not fire.
4. **Health.** Probes for the components the fix touches stay green.

Outcomes:
- Pass: release, then the watch period.
- Fail: people decide whether to revert or ask for a new fix.

---

## 5. How the new agents earn trust

The QA agent and the Code Reviewer each go through three stages, the same way an environment moves from Shadow to Autonomous. Each promotion needs Admin approval.

| Stage | What the agent does | Move on when |
|---|---|---|
| Shadow | Runs on every case. Only the platform team sees the results, which are compared with what people did | Benchmark met, after 20 cases or 4 weeks, whichever comes later |
| Advisory | Results and comments appear on MRs and go to the coding agent as suggestions; nothing blocks | People accept at least 60% of its tests or findings, and no missed Blocker turns up |
| Gating | Its verdict is a required check; a failure sends the change back for rework | End state |

**Benchmarks**

- **QA agent:** past bug fixes from RiteSync and Aegis. A test counts only if it fails on the code before the real fix and passes after it. Target: at least 60% of tests pass that check, with no more than 10% false reproductions.
- **Code Reviewer:** past MRs with planted bugs, plus clean MRs. Target: catch 80% of planted Blockers and 90% of symptom-hiding changes, with no more than 5% false Blockers.

---

## 6. Delivery plan

### How phases work

- **One feature per phase.** Each phase is one epic of 1 to 3 two-week sprints and ships one feature people can use.
- **Release path.** Each phase ends with a demo in LOCAL_STACK and a release behind a feature flag (per product and environment): first to staging in Shadow, then to production.
- **Calendar waits run in the background.** Waits such as 30 days in Supervised mode or 4 weeks in Shadow don't block the team, which builds the next feature meanwhile.
- **Dependency rule.** A phase uses only what earlier phases built. Anything that comes from outside the team is arranged one phase ahead, in that phase's "Lines up for next phase" list.

### Timeline

Rough estimate for an agent team of 4 to 5 engineers: about 26 sprints, roughly 12 months.

| Phase | Feature | Sprints | BRD release |
|---|---|---|---|
| P0 | Foundation slice | S1–S3 | R0–R2 |
| P1 | Shadow healing | S4–S5 | R2 |
| P2 | Approve and run | S6–S7 | R3 |
| P3 | Agent controls | S8–S9 | R3 |
| P4 | Hands-off healing | S10, then a 30-day Supervised run in the background | R4 |
| P5 | AI assistant | S11–S13 | R5 |
| P6 | Fix knowledge | S14–S15 | R5 |
| P7 | Code-fix hand-off | S16–S18 | R5 |
| P8 | QA after coding | S19–S20, then promotion to Gating in the background | R5 |
| P9 | Code review | S21–S22; shadow review of people's MRs runs from S16 | R5 |
| P10 | QA after merge | S23–S24 | R5 |
| P11 | Scale and harden | S25 onward | R6 |

### Dependency check

● means the row's phase builds on the column's phase. Every mark is to the left of the row's own phase: no phase depends on itself or a later phase.

| Phase | P0 | P1 | P2 | P3 | P4 | P5 | P6 | P7 | P8 | P9 | P10 |
|---|---|---|---|---|---|---|---|---|---|---|---|
| P1 Shadow healing | ● | | | | | | | | | | |
| P2 Approve and run | ● | ● | | | | | | | | | |
| P3 Agent controls | ● | ● | ● | | | | | | | | |
| P4 Hands-off healing | | ● | ● | ● | | | | | | | |
| P5 AI assistant | ● | ● | | ● | | | | | | | |
| P6 Fix knowledge | | ● | | | | ● | | | | | |
| P7 Code-fix hand-off | | | ● | ● | ● | | ● | | | | |
| P8 QA after coding | | | | | | ● | ● | ● | | | |
| P9 Code review | | | | | | ● | ● | ● | ● | | |
| P10 QA after merge | ● | | | | ● | | | ● | ● | | |
| P11 Scale and harden | | | | | | | | ● | ● | ● | ● |

### Phase details

#### P0 · Foundation slice · 3 sprints · R0–R2

**After it ships:** a signed-in user sees an F01 incident raised in LOCAL_STACK, with every step in the audit ledger.

- **Builds:**
  - Entra sign-in with basic roles.
  - RiteSync and its environments in the product registry.
  - Audit ledger with hash chain.
  - Temporal, OPA, Kafka and PostgreSQL deployed.
  - Detection for rule F01, plus scenario injection in LOCAL_STACK.
  - Incident list and detail screens.
- **Needs:** nothing; this is the base. If the platform stream already delivers sign-in, the registry or the ledger, this phase connects to them instead.
- **Lines up for P1:**
  - Entra workload identities registered for the agents.
  - Action A01 (re-queue table) defined in the RiteSync action catalog.
- **Done when:** an injected F01 appears as an incident within 60 s, and the audit chain verifies.

#### P1 · Shadow healing · 2 sprints · R2

**After it ships:** when F01 fires, the incident shows what Aegis would have done and why.

**Implementation guide:** [p1-shadow-healing/implementation-guide.md](p1-shadow-healing/implementation-guide.md).

- **Builds:**
  - Incident workflow.
  - Decision gate (`aegis.execution.decide`) with its full test matrix.
  - Remediation agent in Shadow, with "would run" shown on the incident timeline.
  - Agent registry and run history.
  - A resolution record for every closed incident, which seeds fix history.
- **Needs:** P0's incidents, audit ledger, identities, Temporal and OPA.
- **Lines up for P2:**
  - Action-endpoint contract and mock published.
  - RiteSync team implements A01 and A04 against the contract.
  - Signing key created in the secrets vault.
- **Done when:** the gate matrix passes, every decision is audited, and an unreadable kill switch means hold.

#### P2 · Approve and run · 2 sprints · R3

**After it ships:** an operator approves an action in the console; Aegis runs it, verifies it, and can be stopped at any time.

**Implementation guide:** [p2-approve-and-run/implementation-guide.md](p2-approve-and-run/implementation-guide.md).

- **Builds:**
  - Approval workflow: reason required, no self-approval, fresh sign-in.
  - Executor with signed single-use tokens.
  - Precondition re-check and verification.
  - Kill switch.
  - Agent pause.
- **Needs:**
  - P1: incident workflow, gate, remediation agent.
  - P0: roles for the approval right.
  - From P1's list: RiteSync endpoints and the signing key.
- **Lines up for P3:** default autonomy limits per agent, and the change-freeze calendar source, agreed with Admins.
- **Done when:** the kill switch takes effect in under 2 s, and self-approval and token replay are refused.

#### P3 · Agent controls · 2 sprints · R3

**After it ships:** Admins see every agent and change what it may do, without a release.

- **Builds:**
  - Agents screen (list and detail).
  - Pause and resume by scope.
  - Limits, time windows and freezes.
  - Allow-lists.
  - Forced Shadow.
  - Second Admin required to loosen a control (reuses the approval workflow).
  - Controls published to OPA within 10 s.
- **Needs:**
  - P2: pause, kill switch, approval workflow.
  - P1: agent registry and run history.
  - From P2's list: default limits and the freeze calendar.
- **Lines up for P4:**
  - Teams bot app registered and channel chosen.
  - Staging connected to the RiteSync test environment.
- **Done when:** changes apply within 10 s, and loosening without a second Admin is refused.

#### P4 · Hands-off healing · 1 sprint + 30-day run · R4

**After it ships:** F01, F11 and F16 heal on their own; everything else still asks.

- **Builds:**
  - Mode changes with evidence and Admin approval.
  - Retries with backoff, then escalation.
  - F02 holds all extractions.
  - Teams cards for alerts and approvals (first decision wins).
  - Approval escalation and expiry.
- **Needs:**
  - P3: limits and allow-lists, so autonomy is bounded before it is switched on.
  - P2: execution, verification, kill switch.
  - From P3's list: the Teams bot and staging.
- **Lines up for P5:**
  - DGX chat, embedding and reranker endpoints provisioned.
  - Langfuse deployed.
  - Read access to runbook sources (Confluence, SharePoint).
- **Done when:** 30 days in Supervised mode in staging with no wrong action, then Autonomous for the three rules.

#### P5 · AI assistant · 3 sprints · R5

**After it ships:** operators get AI commentary and can ask Aegis questions; nothing the AI says is shown unchecked.

- **Builds:**
  - Model gateway: redaction, injection screening, structured output, fallback.
  - Oversight agent: proposal checks and an hourly audit-chain check.
  - MCP read tools.
  - Knowledge ingestion and retrieval.
  - Commentary.
  - Ask Aegis.
  - AI settings on the Agents screen.
- **Needs:**
  - P3: Agents screen and controls.
  - P1: incidents and run history.
  - P0: audit ledger.
  - From P4's list: DGX endpoints, Langfuse, runbook access.
- **Lines up for P6:**
  - Past RiteSync fixes imported from Jira and Git into fix history.
  - Read-only repository tokens.
  - Component-to-repository mapping.
- **Done when:** retrieval targets are met (recall@10 at least 0.85, faithfulness at least 0.9), no data leaks across products, and the injection test set is blocked.

#### P6 · Fix knowledge · 2 sprints · R5

**After it ships:** each incident shows similar past fixes and a suggested fix the engineer can accept, edit or reject.

- **Builds:**
  - Fix-history search.
  - Similar incidents.
  - Code index of mapped repositories.
  - Fix suggestions with citations.
- **Needs:**
  - P5: gateway, retrieval, oversight.
  - P1: resolution records.
  - From P5's list: imported fixes, repository tokens, repository mapping.
- **Lines up for P7:**
  - Hand-off contract agreed with the coding agent team.
  - Jira project and webhooks.
  - Git and CI deploy-event webhooks.
  - Code owners and protected branches.
  - Fixture repository with seeded bugs.
- **Done when:** the right past fix is in the top 5 at least 70% of the time.

#### P7 · Code-fix hand-off · 3 sprints · R5

**After it ships:** a code fault becomes a merge request that people merge, and Aegis watches until the fault stays gone.

- **Builds:**
  - Hand-off request and approval.
  - Jira ticket with the diagnostic pack.
  - Fix workflow with MR tracking.
  - Test runner sandbox.
  - CI gate.
  - Rework loop with a 3-round budget.
  - Watch period and regression reopen.
- **Needs:**
  - P6: fix suggestions and repository mapping.
  - P2: approval workflow.
  - P3: coding-agent controls.
  - P4: Teams.
  - From P6's list: contract, webhooks, code owners, fixture repository.
- **Lines up for P8:**
  - QA benchmark of 30 to 50 past bug fixes, with their before and after commits.
  - A test profile per repository (image, command, coverage format).
- **Done when:** 5 RiteSync fixes are merged by people, the coding agent can't merge, and the sandbox has no network or secrets.

#### P8 · QA after coding · 2 sprints + promotion · R5

**After it ships:** every agent MR is tested before review; QA's tests must fail on the old code and pass on the new.

- **Builds:**
  - QA agent.
  - Test runs on old and new code.
  - Fixed verdict rules.
  - Rework with a failure report.
  - Promotion from Shadow to Advisory to Gating.
- **Needs:**
  - P7: fix workflow, test runner, MR events, rework loop.
  - P5: gateway and oversight.
  - P6: code index.
  - From P7's list: benchmark and test profiles.
- **Lines up for P9:**
  - Reviewer benchmark: MRs with planted bugs, plus clean MRs.
  - Comment-only GitLab account.
  - A way to make the review a required check on your GitLab tier.
- **Done when:** the benchmark is met and QA runs on every hand-off.

#### P9 · Code review · 2 sprints · R5

**After it ships:** every agent MR gets a scanner and model review on the MR before code owners look.

- **Builds:**
  - Scanners.
  - Model review with symptom-hiding checks.
  - Verdict rule.
  - MR comments and a required check.
  - A rework budget shared with QA.
- **Needs:**
  - P8: QA results, because review runs after QA.
  - P7: MR events and rework loop.
  - P5 and P6: model and code index. This is why shadow review of people's MRs can start as soon as P6 ships.
  - From P8's list: benchmark, GitLab account, required check.
- **Lines up for P10:**
  - A test environment where merged builds deploy, with deploy events.
  - Scenario definitions for F01, F11, F02, F04 and F23.
- **Done when:** the benchmark is met and at least 60% of findings are accepted in Advisory.

#### P10 · QA after merge · 2 sprints · R5

**After it ships:** the merged build is checked in a test environment before release.

- **Builds:**
  - Post-merge trigger.
  - Acceptance and regression reruns on the merged build.
  - Scenario replay.
  - Health probes.
  - Failures go to people to decide on revert or a new fix.
- **Needs:**
  - P8: QA agent and its tests.
  - P7: merge and deploy events.
  - P4: Teams alerts.
  - P0: scenario injection.
  - From P9's list: test environment and scenario definitions.
- **Lines up for P11:** a second product onboarded by the platform stream, with repository mapping, action endpoints and scenarios.
- **Done when:** checks run on every merged fix, and replay works for the release-1 scenarios.

#### P11 · Scale and harden · ongoing · R6

**After it ships:** a second product uses the whole pipeline with no core change.

- **Builds:**
  - Second product configured through the P1 to P10 features.
  - Mutation testing on changed lines.
  - Fix analytics.
- **Needs:**
  - P7 to P10: the full code-fix pipeline.
  - From P10's list: the onboarded second product.
- **Lines up next:** the next products to onboard.
- **Done when:** the second product runs end to end with no core change.

### Definition of done for every story

- [ ] Unit tests, plus policy tests for any change to OPA rules
- [ ] An audit entry for every state change it makes
- [ ] Traces and metrics emitted
- [ ] Behind a feature flag per product and environment
- [ ] Sensitive values redacted wherever text leaves the service
- [ ] Runbook entry for anything on-call might see
- [ ] Demoed in LOCAL_STACK at sprint review

---

## 7. Decisions and open items

### Decisions in this plan

1. **The QA agent and Code Reviewer run on the Aegis side, and the fix workflow orchestrates them.** The coding agent only writes code. The checkers are kept outside the coding agent so they don't share its framework or model.
2. **Order: code → QA → review → people merge → QA.** QA does not write tests before coding. *(Confirmed.)*
3. **QA proves each fix.** Its tests must fail on the old code and pass on the MR.
4. **Rework budget.** QA and review failures share a budget of 3 coding rounds; after that, people take over.
5. **The Code Reviewer never approves or merges.** Its verdict is a required check, and only human code owners merge.
6. **Fixed rules decide.** The model can't override a rule-based blocker, and model findings block only at confidence 0.7 or higher.
7. **The reviewer explicitly checks for fixes that hide the symptom.**
8. **After merge, QA never reverts.** People decide whether to revert or ask for a new fix.
9. **Hand-off goes through Jira first.** A direct API can follow once the coding agent's contract is settled.
10. **Watch period after release.** The longer of 7 days, or 3 times the rule's usual gap between firings.
11. **Promotion path.** New agents move from Shadow to Advisory to Gating on benchmark evidence.
12. **Delivery.** One feature per phase, and every phase builds only on earlier phases.

### Needs input from others

| Item | Who | Needed by |
|---|---|---|
| Accept the hand-off contract (Draft MRs, rework requests, protected paths) | Coding agent team | Before P7 (lined up in P6) |
| Whether the coding agent's backend may run off-premises (BR-AI-01) | Architecture and Compliance | Before P7 |
| GitLab tier: external status checks need Ultimate; otherwise a CI job reads Aegis's verdict | Platform team | Before P9 (lined up in P8) |
| Code owners for each RiteSync repository | RiteSync team | Before P7 (lined up in P6) |
| RiteSync test setup: unit-level first; decide later whether an Oracle container is worth it for integration tests | RiteSync team | Before P8 (lined up in P7) |
| Default autonomy limits and the change-freeze calendar source | Admins | Before P3 (lined up in P2) |
