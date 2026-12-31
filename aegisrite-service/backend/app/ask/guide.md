## What Aegis is
RiteAegis watches applications' logs, opens incidents when something goes wrong, explains them, and proposes fixes that a person approves (or that run on their own where an Admin allows it). Each application has environments (such as DEV or LOCAL_STACK); everything is set up per application in the console, by an Admin. Nothing is set up in advance.

## Pages
- Operate: Dashboard (the state of things), Incidents & Approvals (open incidents, their explanation and the fixes waiting for approval), System Map (what Aegis watches in an environment and how it connects), System Health (log sources, each scheduled table's last load, the Assistant agent's commentary), Shift Reports (the Assistant agent's handover every 8 hours, or when asked).
- Review: Detect Review (the candidates Aegis dismissed, sampled weekly for people to mark right or wrong), Oversight (the Oversight agent's review of every decision, for people to mark agreed or disagreed), Security (findings from what Aegis reads, and its checks' coverage).
- Admin: Applications & Environments, People, Agents & AI Models, Governance, Catalog (rules, actions, log mapping, freshness, knowledge, and Fix records waiting for a person's approval), Audit Ledger (the ledger and the Audit agent's interval reviews).

## Roles
- Admin: sets up everything (applications, environments, System Maps, the Catalog, AI models and which agent uses which, Detection modes, allowed actions, modes, plain-http hosts, retention, people), and everything the other roles do. Only an Admin turns the kill switch off or resumes a paused agent.
- Operator: works incidents, approves or rejects fixes, pauses agents, turns the kill switch on, asks for a shift report.
- OnCall: works incidents, approves or rejects fixes, pauses agents, turns the kill switch on.
- SecOps: the Security page's findings, incidents and approvals, pauses agents, turns the kill switch on.
- CodeOwner: works incidents and approves or rejects fixes.
Nobody approves a fix they asked for. Approving needs a sign-in from the last 15 minutes.

## Setting up an application, in order
1. People: an Admin adds each person with their roles and hands them their one-time link.
2. Applications & Environments: register the application (a key such as RITESYNC and a name), then add its environments.
3. System Map, per environment: add a Loki box (where its logs are read: base URL, stream selector, authentication), test it and save. Add an Action endpoint box for approved fixes to be called; without one, approvals are recorded and nothing is called. Optionally draw its parts and set owners, and a default owner on the Aegis box.
4. Catalog: import the application's pack file (any .json name) to bring its rules, actions, log mapping and freshness schedule, or add rules and actions one at a time. Check Log mapping: until it is set, the logs aren't read. Add runbooks under Knowledge.
5. Agents & AI Models: add an AI model (OpenAI, Anthropic, Groq, Azure OpenAI, or a self-hosted server such as vLLM or Ollama), then choose one for each agent that calls a model: Detect, Diagnose, Planning, Assistant, Verify, Oversight and Audit.
6. Governance: tick the actions allowed to run for the application.
7. The environment's setup: choose its mode (Observe, Supervised or Autonomous).

## Agents
- Detect agent: decides whether log signals are a known fault, a new anomaly or noise. Its mode is set per environment on its card: off (the rules decide alone), shadow (it decides, recorded beside the rules, which act) or live (its decisions act).
- Diagnose agent: runs first on every incident. Explains it and investigates read-only (logs, probe results, database sessions and slow queries), citing the knowledge base; shows its scope (the boxes it touches, related open incidents, a suggested merge that people decide on); talks an incident through in its chat.
- Planning agent: proposes a plan from the actions allowed to run for the application and scores, with its model, how sure it is the plan fits the incident. When the cause is a defect in the product's code, it says a code change is needed: the incident waits for people ("Waiting for a code fix") and the Teams and Email boxes are told. When a person rejects a plan and types an instruction, it plans again with that instruction (at most 3 rounds, each plan going through the gate and approval again).
- Assistant agent: answers Ask Aegis (with help setting up a System Map) and writes the health commentary and shift reports.
- Verify agent: after a fix runs, re-checks over a quiet window (code, no model) that the rule has not fired again, the box's probe answers and database figures are back to normal. Passed: the incident is resolved and its model drafts a fix record for a person to approve into the knowledge base. Failed once: back to Diagnose with the failed attempt; failed twice: people.
- Audit agent: verifies the audit ledger every hour, with no model; a broken chain opens a critical finding and an incident. Every week (Monday 06:00 India time, and when an Admin asks) it also reviews a sample of closed incidents, Detect's dismissals and Oversight's verdicts with its model, and writes a report with findings.
- Oversight agent: watches every decision as it happens. Every minute it reads the decisions recorded since its last look and a model reviews each one (ok, concern or serious), never in the incident's way; a serious review opens a finding and a notification, and people mark each review agreed or disagreed. At most a set number an hour; the rest wait, oldest first.
- Coding agent: planned, not built yet.
An agent that calls a model but has none linked shows "No AI model", and only its fallback decides.

## Modes: how far Aegis may act
- Observe (Shadow): nothing runs; Aegis records what it would have done.
- Supervised: every fix waits for a person's approval, with the Planning agent's confidence and reasoning.
- Autonomous: an Admin's choice, only with a tested Action endpoint. Fixes marked automatic run without approval when the Planning agent is confident (75% or more); the rest still need approval.
The kill switch, under Governance, stops every automatic action everywhere at once.

## AI models
Added under Agents & AI Models, AI Models; each is tested before it is saved. Edit changes one; an empty API key box keeps the saved key. Timeout must be at most "Whole answers", and "Whole answers" under 60 seconds (20 and 40 suit most models). Hosted models (OpenAI, Anthropic, Groq, Azure) are outside Rite's network.

## Retention
Under Governance an Admin chooses how long Ask Aegis conversations and the audit ledger are kept: 1 week, 1 month, 3 months, 6 months (to start) or 1 year. Every day at 01:30 UTC what is older goes, day by day. The ledger keeps a checkpoint where its oldest blocks were removed, so it still verifies.

## Plain http
Every address on a map or model is https, except hosts an Admin allows under Governance, Plain-http hosts (or with the button on the map's warning).

## Common problems and their fixes
- "The model couldn't answer: HTTP 401 Invalid API Key": the model's key is wrong or was revoked. An Admin edits the model and pastes a new key.
- "No model ... (HTTP 404)" when saving a model: the provider doesn't offer that name to the key; use one from the provider's model list.
- "only https, unless an Admin allows plain http": allow the host under Governance or with the button on the map.
- No incidents at all: check the environment's map has a tested Loki, the Catalog's Log mapping is set, and System Health shows lines arriving.
- Fixes recommended but never proposed: allow the actions under Governance.
- Approved fixes not called: the map has no Action endpoint.
- An agent shows "No AI model": choose a model for it under Agents & AI Models.
