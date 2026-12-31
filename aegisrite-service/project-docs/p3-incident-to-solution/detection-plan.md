# Phase 3 · Detection: Implementation Plan

**Status:** draft for approval. Nothing here is built yet.
**Branch:** `phase-3-detection`, cut from `main` at `db079e3`.
**Source plan:** *Aegis — POC Phase 1 Plan: Incident to Approved Solution* (13 Oct 2026). That plan is repo Phase 3.
**Covers:** the detection half of that plan.
- Sprint 1: P1-01 to P1-09.
- Sprint 2: P2-01 to P2-08.

Decisions in this plan are numbered **G1–G17**. Phase 1 used D and Phase 2 used E. F is skipped because "F1" would read like a fault code.

**Revised 14 Oct with your answers on D1, D4, D6 and D7:**
- **D1:** rule definitions live in the knowledge base (G5, G11).
- **D4 and D6:** hosts, ports and the model endpoint come from `.env` now and from the database later, once a settings screen exists (G17).
- **D6:** Aegis reads **DEV** for now. Which environments it reads is a `.env` list (G15), so SIT can be added later without a code change.
- **D7:** Teja is preparing the labelled logs.

---

## 1. What ships

At the end of Sprint 2, real RiteSync logs from DEV flow into Aegis and become **candidates**. The **Detection agent** decides whether each candidate becomes an incident, a Suspected incident or a logged dismissal. A deterministic **fallback** makes sure known faults still open within 60 s when the model is slow or off.

### Demo, in LOCAL_STACK and RiteSync DEV

1. Replay the recorded F01 sample. Within 60 s an F01 incident opens, showing:
   - the Detection panel: "known fault F01", confidence and reasoning;
   - the Evidence panel: log lines with time and request id.
2. Replay an error that no catalog fault describes. An **Unclassified anomaly** incident opens in the Investigate tier, with a priority based on its impact. The sample app's "Fusion returned 502" line is no longer the example: under G5 it is F01 itself.
3. Replay a harmless pattern. No incident opens, and the **Dismissals** page shows the agent's reason.
4. Replay a low-confidence case. It opens as **Suspected**. Confirm it and it becomes Open; dismiss another with a reason.
5. Stop the model endpoint and replay F01 again. The incident still opens within 60 s through the fallback, marked "decided by fallback".
6. Open the audit ledger: candidate, decision and incident entries are all there, and the chain verifies.

### Done when

This plan's share of the POC acceptance criteria passes:

| Criterion | What this plan delivers |
|---|---|
| AC1 | A fault in the test logs opens an incident within 60 s, with evidence |
| AC2 | At least 3 POC rules fire on real logs and stay silent on a clean day. Needs D1 and D6. |
| AC3 | Agent precision ≥ 0.9 on the labelled set; no known fault missed, counting the fallback. Needs D7. |
| AC4 | An unknown anomaly opens an Unclassified incident with impact-based priority; low confidence opens it as Suspected |
| AC5 | With the model stopped, known faults open within 60 s and a persistent unknown anomaly opens within 10 minutes |
| AC10 (part) | Candidate, decision and incident are in the ledger, and the chain verifies |
| AC11 | Every dismissed candidate is logged with its reason and appears in the weekly review |

---

## 2. Scope

### In this plan
- **Signals in (P1-01, P1-02):** connector to Kafka, ingest, the normalised envelope, redaction, dead-letter topic.
- **Candidates (P1-03, P1-04, P1-05):** rule conditions in the pack; the four rule-free checks.
- **Deciding (P1-07, P2-01, P2-04, P2-05):** a durable workflow per candidate group, the Detection agent, validation, confidence, the fallback, anomaly grouping and storms.
- **Incidents (P1-06, P2-03):** a `create_incident` path for the agent and fallback; structured evidence; the Suspected state; Unclassified anomalies.
- **Review (P2-06):** dismissal log and weekly review queue.
- **LLM gateway (P1-08):** the minimum the agent needs.
- **Proof (P1-09, P2-07, P2-08):** replay harness, detection evaluation, shadow comparison week.

### Not in this plan
- The solution half of the plan (Sprint 3): action catalog, solution graph, citations. kb is connected here (P2-02, G11), and Sprint 3 reuses that connection.
- Approval experience and end to end (Sprint 4), except the incident-page panels detection needs: Evidence, Detection, and Suspected actions.
- Rule writer, Teams, autonomous mode, the RBAC and agent-limit screens. These are out of Phase 1 by the source plan.

---

## 3. Decisions for approval

Each row is my recommendation. The sections that follow assume these.

| # | Decision | Recommendation | Why |
|---|---|---|---|
| G1 | Where detection runs | **One new container, `signals`**, from the backend image. It runs the Loki connector, ingest, the pre-filter and the anomaly checks as tasks in one process, under `backend/app/signals/`. | Shares the backend's models, config, pack loader and redaction. The modules stay separate, so ingest and detect can split into two services later. |
| G2 | Kafka (your call, 14 Oct) | **Apache Kafka replaces Redpanda** and joins the base stack:<br/>• one broker, `apache/kafka`, in **KRaft mode** (no ZooKeeper);<br/>• topics created at start-up by a one-shot init step: `signals.raw.ritesync`, `signals.norm.ritesync`, `signals.dlq.ritesync`, `candidates.ritesync`, and the existing `aegis.detections`, which stays for `inject_f01`;<br/>• `redpanda` and `redpanda-console` leave the compose file;<br/>• an optional `kafka-ui` sits under the `tools` profile.<br/><br/>The backend's `aiokafka` client is unchanged. `REDPANDA_*` settings are renamed `KAFKA_*`. | The team knows Kafka. The source plan specifies these topics, and Kafka is what makes "no candidate lost" hold across restarts. |
| — | Container count | With G1, G2 and G11 the base stack goes from **7 to 9** (`signals`, `kafka`), plus kb's containers (`kb-api`, `kb-worker`, `qdrant`, `tei`) in Sprint 2. | Your rule is to ask before adding containers. Approving this plan approves these. |
| G3 | Redaction | **Redact in the connector**, through the SDK's `Redactor` hook, so nothing unredacted reaches Kafka. Ingest checks `redaction_version` and refuses unstamped events to the dead-letter topic. Use **one pattern library**: move kb's `aegis_kb.redaction` into a small shared package, `sdk/redaction`, used by kb, the connector and the LLM gateway. | The SDK says there must be one authoritative library, not a third copy. Lines from RiteSync's own Loki never passed through Aegis's Alloy redaction. |
| G4 | Reading RiteSync's log format | A per-product **signal mapping**, `backend/packs/ritesync/signals.yaml`. It says where level, component, entity, request id and time come from: JSON fields first, regex otherwise. It is written from real DEV lines, mostly from stream labels (§5), in story 3. Until then it maps the sample app's JSON format. | The connector deliberately doesn't map fields (its README); this is the "product's signal mapping" it refers to. |
| G5 | Rule definitions live in the knowledge base (D1) | The **knowledge-base fault catalog**, `packs/ritesync/knowledge/catalog/faults/Fxx.json`, is the single source of truth for a rule: description, component, tier, the linked action, and a new **`detection`** block of conditions (§6.1). `catalog_item.schema.json` gains the optional `detection` and `action` fields.<br/><br/>The backend's pack sync **builds the `rules` table from those files**. Only faults with a `detection` block and `enabled: true` become rules; `rules.yaml` stops being hand-written. The kb service indexes the same files for the agent (G11). | One place to define a rule, as you asked. The pre-filter and the fallback read the synced copy in Postgres, so they keep working when the kb service is down. That is what the 60 s guarantee needs. |
| G6 | Candidates are stored | Every candidate is a Kafka message **and** a row in `detection_candidates`. | The dismissal log, audit, evaluation and shadow week all need them later. |
| G7 | How a decision is made durably | **A Temporal `DetectionWorkflow` per candidate group**, started or signalled by a small consumer of `candidates.ritesync`. The agent is one activity with a **30 s** limit. A timeout or error goes to the fallback inside the same workflow. | Same pattern as `IncidentWorkflow`. A crash mid-decision resumes rather than losing the candidate (P2-05). |
| G8 | The agent can't dismiss a known fault | An **exact rule match is never dismissed**. If the agent calls it noise, it opens as **Suspected** instead. | Protects AC3, "no known fault missed", even when the agent is wrong. |
| G9 | Incidents with no rule | Two **platform rules seeded for every product**: **U01 "Unclassified anomaly"** and **U02 "Anomaly storm"**. Both are tier `investigate` with no action. U01 groups by component with a 30-minute window; U02 groups by product. | Incidents, grouping keys and the gate all assume a rule. Reserved codes keep that true without making `rule_id` optional everywhere. |
| G10 | Suspected | A new incident state, **SUSPECTED**, for confidence below **0.75** (set in `.env`). The incident workflow proposes no action until someone confirms. Dismissing closes it with reason `dismissed` and records `false_positive` in its resolution record. | This is the plan's P2-03, built on the existing lifecycle and resolution records. |
| G11 | What the agent knows | **P2-02 stays in Sprint 2.** kb joins the stack (Qdrant and TEI, as decided 14 Oct), and the backend calls it:<br/>• `search_rules` asks kb for the fault catalog and runbook passages;<br/>• `search_past_incidents` uses kb's similar-incident search, plus Postgres for the same rule, component or template in `incidents`, `fix_history` and dismissals.<br/><br/>If kb doesn't answer within **3 s**, both tools fall back to the Postgres copy of the rules (G5) and the Postgres incident query, and the decision notes "knowledge base unavailable". | The definitions are in kb (D1), so the agent reads them there. The 3 s fallback keeps a kb outage from turning into an agent timeout. |
| G12 | Agent shape | **Fixed graph with a single decision.** Code gathers the context by calling the five read tools. The model makes **one structured decision**, with at most one retry if its output fails the schema. Code then validates and acts. | Fits within 30 s on a self-hosted model, is predictable, and the model can't wander. The plan's tool list becomes the graph's tool registry. |
| G13 | LLM gateway | A small **OpenAI-compatible client** in `backend/app/ai/`. It does JSON-schema output, timeouts, redaction and injection screening, and returns a typed **Unavailable** result. Provider is `stub` until D4. **Trace to Tempo** with OpenTelemetry now; **defer Langfuse**. | Langfuse v3 needs its own ClickHouse, Redis and object store, which is several more containers. Tempo is already running. |
| G14 | Audit names | Keep **`INCIDENT_DETECTED`** as the plan's "INCIDENT_RAISED". Add `CANDIDATE_RAISED`, `DETECTION_DECIDED`, `CANDIDATE_DISMISSED`, `INCIDENT_CONFIRMED` and `SUSPECTED_DISMISSED`. Signals themselves are **not** audited: candidates carry the ids of their evidence signals. | Renaming splits the existing, immutable history. Auditing 1,000 lines a second would swamp the ledger. |
| G15 | The RiteSync environments (D6) | **Which environments Aegis reads is a `.env` list** (§13.1), not code: `RITESYNC_LOKI_ENVIRONMENTS=DEV,SIT` today. Adding, dropping or switching one is an `.env` change and a restart.<br/><br/>At start-up the backend makes sure each listed environment is in the registry. New ones are created **Supervised**, not Safe Mode, with `mock_actions` set. An environment removed from the list stops being read; its incidents and history stay. Governance changes to allow Supervised for an environment flagged `mock_actions`.<br/><br/>Each listed environment gets one connector instance reading its Loki. Its Grafana is used only for "open in Grafana" links on evidence lines.<br/><br/>**DEV is the POC environment for now** (your call, 14 Oct): the shadow week, the one-week run and the demo run on it. SIT can be added to the list later. Replays go into `LOCAL_STACK` as injected. | You want to change environments as needed, and the settings screen will take this over later (G17). Today only Safe Mode environments may be Supervised. |
| G16 | Where agent quality is measured | **In CI:** everything deterministic, meaning the rule fixtures, the anomaly checks, fallback recall, and schema and negative tests against the stub model. **Agent precision** runs with `make eval-detection` against the D4 endpoint, and its report is committed. | CI can't reach a model inside Rite's network. Precision measured against a stub would mean nothing. |
| G17 | `.env` now, database later (D4, D6) | Code never reads hosts, ports, credentials or the model endpoint directly. It asks two small interfaces:<br/>• **`SourceSettings`**: per product and environment, the Loki URL, tenant, auth and Grafana URL;<br/>• **`ModelSettings`**: provider, base URL, model, key and timeout.<br/><br/>Phase 3 ships the **`.env`-backed** implementation only. A later phase adds a database-backed one, filled from a settings screen, and switches to it with one setting. | Moving to "saved from the UI" is then a new implementation, not a rewrite. The rule that every setting comes from `.env` with no defaults still holds today. |

---

## 4. Architecture

```mermaid
flowchart LR
  subgraph EXT["RiteSync DEV, from .env"]
    LOKI["RiteSync Loki<br/>read-only"]
  end
  subgraph SIG["signals container (new)"]
    CONN["Loki connector<br/>redacts at source"]
    ING["Ingest<br/>map, validate"]
    PRE["Pre-filter<br/>rule conditions"]
    ANO["Anomaly checks<br/>new type, spike, SLA, silence"]
  end
  subgraph BUS["Kafka"]
    RAW[("signals.raw")]
    NORM[("signals.norm")]
    DLQ[("signals.dlq")]
    CAND[("candidates")]
  end
  subgraph WRK["worker container"]
    DW["DetectionWorkflow<br/>per candidate group"]
    AG["Detection agent<br/>30 s limit"]
    FB["Fallback rules"]
    IW["IncidentWorkflow<br/>existing"]
  end
  GW["LLM gateway"]
  MODEL["Model endpoint (D4)"]
  DB[("PostgreSQL")]

  LOKI --> CONN --> RAW --> ING
  ING --> NORM
  ING --> DLQ
  NORM --> PRE --> CAND
  NORM --> ANO --> CAND
  CAND --> DW
  DW --> AG
  DW --> FB
  AG --> GW --> MODEL
  AG --> IW
  FB --> IW
  DW --> DB
  IW --> DB
```

*Detection path: one new container (signals), one new workflow, four topics.*

### Containers (base stack, 9)

The 7 existing containers (`database`, `redis`, `core`, `opa`, `backend`, `worker`, `frontend`), plus:
- **`signals`** (new): `python -m app.signals`, from the `aegis-backend` image.
- **`kafka`**: Apache Kafka, single broker, KRaft mode. It replaces `redpanda`, and a one-shot `kafka-init` creates the topics. `kafka-ui` is optional, under `tools`.

From Sprint 2 (G11), kb's containers join too: `kb-api`, `kb-worker`, `qdrant` and `tei`. kb uses its own database in the shared PostgreSQL container, so no extra database container is added.

### Code layout

| Path | What |
|---|---|
| `backend/app/signals/` | `runner.py` (starts the tasks), `ingest.py`, `mapping.py`, `prefilter.py`, `anomaly/` (`templates.py`, `rates.py`, `freshness.py`, `silence.py`), `candidates.py`, `kafka.py` |
| `backend/app/detection/` | `workflow.py` (DetectionWorkflow), `activities.py`, `agent/` (`graph.py`, `tools.py`, `prompt.py`, `schema.py`), `fallback.py`, `validate.py`, `consumer.py` (candidates → workflow) |
| `backend/app/ai/` | `gateway.py`, `providers.py` (openai-compatible, stub), `screening.py` |
| `sdk/connector/` | `KafkaSink` (the "production sink" its docstring promises), plus the redactor wiring |
| `sdk/redaction/` | New shared package; kb's pattern library moves here (G3) |
| `schemas/signals/` | `signal-envelope.v1.json`, `candidate.v1.json`, `dlq-record.v1.json`; models are generated from these |
| `packs/ritesync/knowledge/catalog/faults/` | The rule definitions: a `detection` block and an `action` per POC fault (G5) |
| `backend/packs/ritesync/` | `signals.yaml` (G4). `rules.yaml` becomes output of the pack sync, no longer hand-written. |
| `backend/app/settings/` | `SourceSettings` and `ModelSettings` interfaces with their `.env` implementations (G17) |
| `backend/app/knowledge/` | kb client and the token it requires (G11) |
| `scripts/replay/` | Replay harness and recorded fixtures (P1-09) |

---

## 5. Signals in (P1-01, P1-02)

### What RiteSync's Loki looks like (checked 14 Oct, DEV host, read-only)

- **Access:** Loki answers with **no token and no tenant**. Each product is its own `job`; RiteSync's is **`job="rite-sync"`**. The selector is per environment in `.env` now (`RITESYNC_DEV_LOKI_SELECTOR`), and moves to the settings screen later (G17).
- **SIT's host did not answer from the machine this was checked on**: the connection timed out. That doesn't block this plan, because it uses DEV for now; it matters when SIT is added.
- **Labels do most of the mapping.** RiteSync's streams already carry:
  - `component` and `service_name`, `level`;
  - **`entity_id`**, the table, e.g. `INV_SUPPLY`;
  - **`request_id`**, `correlation_id`, `trace_id`;
  - **`event`**, e.g. `target.merge`, `load.finished`, `bip.login`;
  - **`error_code`**, e.g. `RS-TGT-040`, `RS-TGT-001`, `RS-LDR-001`, `RS-API-040`.

  The mapping (G4) reads labels first and the line second.
- **Two line formats:** JSON from the Java services (`ts`, `level`, `service`, `logger`, `traceId`, `requestId`, `stage`, `event`, `msg`), and plain text from Python and Spring services.
- **The job holds more than RiteSync.** Next to `ritesync-loader`, `ritesync-backend` and `ritesync-ui` it carries `sentinel`, `simulator`, `mock-fusion`, `mock-teams`, `llm-gateway`, `codelab`, `dashboard` and others. There are also two generations of names, `loader`/`backend` and `ritesync-loader`/`ritesync-backend`. Their errors (for example Sentinel's `ORA-01109`) are not RiteSync faults. The selector must narrow to the product's own components, e.g. `{job="rite-sync", component=~"ritesync-.*"}`, once the RiteSync team confirms which components are the product (§17).
- **Volume:** about 95,000 lines in 24 h on DEV, about 1 line a second, with errors under 1%. Well within the connector's limits.
- **F01 on DEV:** no real "502 Bad Gateway" line appeared in 24 h; a text search for "502" only matched request id `5004`. F01's `detection` block therefore matches on `error_code` and `event` once RiteSync gives the code for a BIP 502. Until then it uses a text pattern, tested by replay.

### Flow
1. **Connector.** `loki-tail` runs inside `signals` with the RiteSync instance file (from D6), using the existing cursor and windowing.
   - The runner applies the shared redactor, then `KafkaSink` publishes to `signals.raw.ritesync`.
   - The key is `environment:component`, as `SignalEvent.partition_key` already defines.
2. **Ingest** consumes `signals.raw.ritesync`. For each event it:
   1. applies `signals.yaml` to fill `level`, `component_instance_id`, `entity_id`, `request_id`, and a parsed `time` when the line has its own;
   2. validates the event against `signal-envelope.v1.json`;
   3. refuses events with no `redaction_version`;
   4. drops ids it has already seen, keeping a 10-minute window of ids, because the connector is at-least-once;
   5. publishes to `signals.norm.ritesync`.
3. **Dead letters.** Invalid events go to `signals.dlq.ritesync` as `{event, reason, stage, at}`, for example "no timestamp" or "not redacted". They are counted in a metric and never block the stream.

### Envelope
The SDK's `SignalEvent` (TRD 8.1) is already the envelope. P1-02 adds:
- the **JSON Schema** files for it and for candidates;
- a CI step that **generates** the pydantic models from the schemas and fails if they drift (the same pattern as `contracts/decision-gate`).

### Target
A log line reaches `signals.norm` within **5 s** of reaching Loki. That is poll interval 2 s (instance setting), plus `lag` 3 s, plus under 0.5 s of processing. The redaction test corpus shows **zero leaks**: kb's corpus moves with the library, and the sample app's canary lines are added.

---

## 6. Candidates (P1-03, P1-04, P1-05)

The pre-filter and the anomaly checks consume `signals.norm.ritesync`. They emit **candidates**, never incidents.

### 6.1 Rule conditions (pre-filter)

The conditions live in the kb catalog entry (G5). Example for **F01** as the catalog defines it ("502 Bad Gateway on one table"). The new fields are `action` and `detection`; the rest is today's file:

```json
{
  "item_id": "F01",
  "kind": "fault",
  "title": "502 Bad Gateway on one table",
  "component": "Fusion BIP",
  "severity": "medium",
  "tier": "auto",
  "description": "Fusion BI Publisher returned 502 for one table's extract...",
  "usual_fix": "Re-queue the table ... (runbook R1).",
  "action": {"code": "A01", "parameters": {"table": "{entity}"}},
  "detection": {
    "enabled": true,
    "grouping_window_seconds": 900,
    "match": {
      "component": ["ritesync-loader"],
      "level": ["error"],
      "labels": {"event": "bip.extract", "error_code": "RS-BIP-502"},
      "message_regex": "502 Bad Gateway"
    },
    "entity": "entity_id",
    "threshold": {"count": 1, "within_seconds": 60},
    "partial_after": 1
  }
}
```

How the fields work:
- **`match`:** every condition listed must hold for a line.
- **`entity`:** the named regex group, or a mapped field, that names the entity.
- **`threshold`:** a full match once reached.
- **`partial_after`:** a matching line below the threshold raises a "partial" candidate.

The pack sync maps the catalog fields onto the existing `rules` columns:
- `title` becomes `name`, and `description` becomes the `signature` the agent reads;
- severity becomes the default priority: critical → CRITICAL, high → HIGH, medium → MEDIUM, low → LOW;
- `tier` stays as it is;
- the action becomes `action` and `action_parameters`.

About this example:
- The `event` and `error_code` values above are **placeholders**: no BIP 502 has been seen on DEV yet.
- `match.labels` matches stream labels exactly; `message_regex` matches the line.
- `entity` names a label (`entity_id`) or a named regex group.
- Every condition present must hold, so a rule can match on labels alone once RiteSync confirms the code.

- **Full match:** the threshold is reached. This is "exact rule match" for the fallback.
- **Partial match:** lines match but are below the threshold. At most one partial candidate per rule and entity per grouping window. The agent decides on it; the fallback never opens one.
- Evaluation keeps per-rule, per-entity sliding counters in memory, rebuilt from `signals.norm` on restart by reading back the longest window.
- **P1-04:** the 3–5 POC rules (D1) get the same block. Each rule has:
  - a recorded fixture that must raise it;
  - one shared "clean day" fixture on which nothing may fire.

### 6.2 Rule-free checks (P1-05)

| Check | How | Raises a candidate when | State |
|---|---|---|---|
| New error type | **Drain** template mining (`drain3`) on warn and error lines, per component | A template first seen less than 24 h ago passes a small volume floor (3 lines) | `log_templates` table |
| Error-rate spike | Per-component errors per minute against a baseline for the same hour of day (EWMA over 7 days) | The rate is over **3×** baseline and at least 10 errors a minute | `signal_baselines` table |
| Freshness or SLA breach | Per-table expected load interval from a pack `freshness:` section (RiteSync input), checked against "load finished" lines | A table misses its interval plus a grace period | in memory, from `signals.norm` |
| Signal silence | Last line seen per source (connector instance and component) | Nothing for **2 min** from a source whose baseline expects lines | in memory |

- **Baselines.** `python -m app.signals learn --days 7` reads 7 days of history through the connector into the baseline tables. Until it has run, spike and silence checks are marked `cold` and raise nothing.
- **Persistence for the fallback.** Each anomaly check re-raises its candidate with `persisted_minutes` set when the condition still holds at 10 minutes. This is what the fallback acts on (§7.4).
- **Probe thresholds.** These are out until RiteSync names a probe; the freshness check covers the SLA case.

### 6.3 The candidate

Stored in `candidates.ritesync` and the `detection_candidates` table:

- **Identity:** `id` (a ULID), `product`, `environment`.
- **What raised it:**
  - `kind`: `rule_match`, `new_error_type`, `rate_spike`, `freshness_breach` or `silence`;
  - `rule_code` and `match`: `full` or `partial`;
  - `component`, `entity`, and `group_key` (§7.1).
- **When and how often:** `first_seen`, `last_seen`, `count`, `persisted_minutes`.
- **Evidence:** up to 20 lines, each `{signal_id, time, level, component, request_id, line}`.
- **Status:** `pending`, `incident`, `suspected` or `dismissed`.

---

## 7. Deciding (P1-07, P2-01, P2-04, P2-05)

### 7.1 One workflow per candidate group

A small consumer in the worker container reads `candidates.ritesync`. It writes the candidate row, then **signals-with-start** `DetectionWorkflow` with id `detect:{product}:{env}:{group_key}`:
- **Rule matches:** `group_key` = `{rule}:{entity}`, the same shape as incident grouping.
- **Anomalies:** `group_key` = `anomaly:{component}:{30-minute bucket}`. This is how "similar candidates are grouped per component per 30 minutes" (P2-04).

Related candidates arriving while a decision is in progress join it, so they are not decided twice. If an incident is already open for the key, the decision becomes a **repeat** on that incident (the existing `record_repeat`).

### 7.2 The workflow

```mermaid
sequenceDiagram
  participant C as Candidates consumer
  participant W as DetectionWorkflow
  participant A as Agent activity
  participant F as Fallback
  participant I as IncidentWorkflow
  C->>W: 1 signal-with-start (candidate)
  W->>A: 2 classify (limit 30 s)
  alt agent answered
    A-->>W: 3 decision (outcome, confidence, reasoning)
    W->>W: 4 validate
    W->>I: 5 create incident (Open or Suspected) or dismiss
  else timeout, model unavailable or agent paused
    W->>F: 3 fallback rules
    F-->>W: 4 open, wait for persistence, or log
    W->>I: 5 create incident (decided by fallback)
  end
```

*One decision per candidate group. Steps 3 to 5 take one branch or the other.*

1. Write `CANDIDATE_RAISED` (audit).
2. If the Detection agent is **paused** (existing agent controls), or the model is known to be down, go straight to the fallback.
3. Run the `classify_candidate` activity on its own task queue, `ritesync.detection`, so model latency never delays incident or action workflows. It has `start_to_close` 30 s, and a retry only for transient errors that still fit inside the 30 s budget.
4. **Validate** (§7.3), then act (§8). Write `DETECTION_DECIDED` with `decided_by: agent|fallback`.

### 7.3 The Detection agent (P2-01, G12)

A LangGraph graph with fixed nodes:

1. **Context.** Code calls the read tools:
   - `get_log_window`: ±5 min around the candidate, from Loki through the connector's client; read-only, redacted, at most 200 lines.
   - `get_metrics`: the component's error rate and baseline, from `signal_baselines`.
   - `get_recent_changes`: returns "no change source connected" in the POC (none exists yet), so the prompt never invents one.
   - `search_rules`: catalog entries and runbook passages from kb for the candidate's component and lines. Falls back to the Postgres copy of the rules if kb is slow (G11).
   - `search_past_incidents`: the last 10 with the same rule, component or log template, with their outcome and category.
2. **Decide.** One model call through the gateway. JSON-schema output:
   - `outcome`: `known_fault`, `new_anomaly` or `noise`;
   - `rule_code`: required when the outcome is `known_fault`;
   - `entity` and `priority`: priority only for new anomalies;
   - `group_with_incident`: optional;
   - `confidence`: 0–1;
   - `reasoning`: at most 600 characters;
   - `evidence_ids`: references to the candidate's evidence lines.

   Log text goes in as **quoted data**, never as instructions (§10).
3. **Validate.** Four checks:
   - **The named rule exists** and is enabled.
   - **Every evidence id belongs to this candidate**, so lines are real and not invented.
   - **The entity is valid:** it matches `ENTITY_PATTERN` and appears in the evidence or the candidate.
   - **The incident is not a duplicate:** an open incident with the same grouping key turns it into a repeat.

   A failed check is retried once with the error, then falls back.
4. **Act.**
   - Confidence ≥ 0.75 opens the incident as **Open**.
   - Confidence below 0.75 opens it as **Suspected**.
   - `noise` dismisses the candidate, except for a full rule match, which becomes Suspected (G8).

**Caps:**
- At most 2 model calls per decision.
- Input of at most 8k tokens and output of at most 800.
- 25 s of wall time inside the 30 s activity.
- No tool can run a fix: the only write tools are `create_incident` and `dismiss_candidate`.

Each run is recorded in the existing `agent_runs` and `agent_steps` tables, with input and output as digests. A new agent row, `detection` ("Detection agent", identity `aegis-detection`), joins the registry, so **pause and resume work through existing governance**.

### 7.4 Fallback (P1-07, P2-05)

The fallback runs when the agent times out, errors or is paused.

| Candidate | Fallback |
|---|---|
| Full rule match | Open the rule's incident at once, with the rule's tier and priority |
| Partial rule match | No incident. Kept pending; a later full match opens it. |
| Freshness or SLA breach | Open **U01** at once, priority High |
| Other anomaly, not yet persisted | Kept pending. The anomaly check re-raises it at 10 minutes if the condition still holds. |
| Anomaly persisted 10 minutes | Open **U01**, priority from impact (§8.2) |

So a known fault's worst case is **5 s** to `signals.norm`, plus **1 s** to a candidate, plus **30 s** agent timeout, plus **~3 s** to create: about 40 s, inside the 60 s target. With the agent paused or the model known to be down, it is about 10 s.

---

## 8. Incidents (P1-06, P2-03, P2-04)

### 8.1 `create_incident`, for the agent and the fallback

The existing `IncidentService.accept_detection` stays the single entry point. `DetectionEventIn` and the workflow's `Detection` type gain optional fields:
- `classification`: `known_fault` or `new_anomaly`;
- `confidence`, `reasoning`, and `decided_by`: `agent`, `fallback` or `api`;
- `priority`: an override, used for U01 and U02;
- `suspected: bool`;
- `evidence`: the structured lines;
- `candidate_ids`.

The Detection activities call the service in-process. `POST /incidents/events` keeps working and accepts the new fields, so `inject_f01` and the console's Simulate button still work. Simulate is fixed to send the sample's evidence lines.

Grouping and duplicate checks are the existing ones: grouping key, partial unique index, `source_event_id`. A repeat on the same rule and entity adds to `detection_count` and the timeline.

### 8.2 Unclassified anomalies (G9)

**U01** incidents group by `product:env:U01:{component}` with a **30-minute** quiet window. Priority comes from impact, not from a rule:

| Impact observed | Priority |
|---|---|
| Freshness SLA breached, or loads failing | HIGH |
| Error rate ≥ 3× normal, no SLA breach | MEDIUM |
| New error type, low volume, no visible impact | LOW (Suspected if confidence is low) |

**Storm:** more than **10** U01 decisions on one product in an hour opens one **U02** "Anomaly storm" incident at HIGH. Further anomalies that hour join it as repeats rather than opening their own.

### 8.3 Suspected (P2-03, G10)

- A new state, `SUSPECTED`, and a new close reason, `dismissed`. This needs a migration of the two check constraints.
- `IncidentWorkflow` gains a branch, behind `workflow.patched("suspected-v1")`, because open incidents may already be running:
  - if the incident starts as Suspected, it waits for a `confirm` or `dismiss` signal before it asks the remediation agent for anything;
  - the quiet window still applies, so a Suspected incident that never recurs closes as `fault_cleared`.
- **Confirm** (`POST /incidents/{id}:confirm`, Operator or Admin): moves the incident to OPEN, writes `INCIDENT_CONFIRMED`, then runs the normal proposal step. That is where the solution step will start in Sprint 3.
- **Dismiss** (`POST /incidents/{id}:dismiss`, reason required): moves the incident to CLOSED with `close_reason=dismissed`, writes `SUSPECTED_DISMISSED`, and sets the resolution record's category to `false_positive` with the reason as its note. That record is the "feedback" the source plan asks for.

### 8.4 Evidence and the Detection panel

- **Evidence:** `diagnostic_pack.evidence` becomes a list of `{time, level, component, request_id, line}`. The existing Evidence panel shows time and request id per line, and still reads the old `evidence_logs` list for older incidents.
- **Detection panel** (small, new): classification, rule or "Unclassified", confidence, reasoning, and whether the agent or the fallback decided. It also links to the candidates.

---

## 9. Dismissal log and weekly review (P2-06)

- Every `noise` decision writes `CANDIDATE_DISMISSED`. The candidate is set to `dismissed`, with the reason and the decision attached.
- **Review queue:** every Monday a schedule (Temporal, like the existing heartbeat schedule) samples the week's dismissals into `dismissal_reviews`:
  - all with confidence below 0.9;
  - plus 20 at random.
- **Console:** a **Dismissals** page lists the log, filterable by week, check type and component. The review tab shows the sample.
- **Verdicts:** a reviewer marks each sampled item "correct" or **"should have been an incident"**, with a note. Marked items are exported into the detection evaluation set by `make export-missed`, which writes JSONL under `packs/ritesync/eval/detection/`.

---

## 10. LLM gateway (P1-08, G13)

- **Client:** `backend/app/ai/gateway.py` with one method, `complete_structured(task, messages, schema, timeout)`. It returns either a parsed object or `Unavailable(reason)`, and never raises for model problems.
- **Providers:**
  - `openai`: any OpenAI-compatible endpoint, such as vLLM on the DGX or the interim endpoint, using `response_format: json_schema`;
  - `stub`: deterministic, for tests and until D4.

  Chosen by `LLM_PROVIDER` in `.env`.
- **Before sending:**
  - shared redaction (G3) on every message;
  - **injection screening:** log text is wrapped as quoted data with an explicit "data, not instructions" boundary. Lines that look like instructions to a model are flagged in the decision, not removed, so a person can see them;
  - a size cap.
- **After receiving:**
  - schema validation;
  - one repair attempt if the output fails the schema;
  - then `Unavailable("invalid_output")`.
- **Timeouts:** per call from `.env`, always below the caller's budget.
- **Tracing:** an OpenTelemetry span per call, sent to the existing Tempo. It records model, tokens, latency and outcome, but no prompt text. Langfuse is deferred.

---

## 11. Data model changes (migrations 0012 onward)

| Change | Detail |
|---|---|
| `rules.detection` (JSONB, nullable) | The rule's detection block, synced from the pack |
| Platform rules U01, U02 | Seeded per product; the pack sync never disables them |
| `incidents` | Adds `classification`, `confidence` (numeric), `reasoning` (text), `decided_by`. Adds `SUSPECTED` to the states constraint and `dismissed` to close reasons. |
| `detection_candidates` | §6.3. Indexes on (product, environment, status, first_seen) and `group_key`. |
| `detection_decisions` | One per DetectionWorkflow decision: outcome, rule, entity, priority, confidence, reasoning, `decided_by`, model, latency, agent run id, incident id, `shadow` (bool) |
| `dismissal_reviews` | decision id, week, sampled reason, verdict, reviewer, note, reviewed_at |
| `log_templates` | product, component, template id, template text, first_seen, last_seen, count |
| `signal_baselines` | product, component, hour of week, error and line rate EWMAs, samples |
| `environments.mock_actions` (bool) | New flag (G15). The environments themselves come from the `.env` list at start-up, not from a migration. |
| Agent `detection` | Registry row and default controls (not paused) |

---

## 12. API and console changes

**API (v1):**
- `POST /incidents/{id}:confirm`
- `POST /incidents/{id}:dismiss`
- `GET /detection/candidates`
- `GET /detection/decisions`
- `GET /detection/dismissals`
- `GET /detection/reviews?week=`
- `POST /detection/reviews/{id}`
- `POST /incidents/events` gains the optional fields in §8.1.

**Roles:**
- Confirm and Dismiss: Operator or Admin.
- Reviews: any role, in line with the 14 Oct "everyone has access for now".

**Console:**
- Incident page: Detection panel and structured Evidence.
- Suspected badge and Confirm/Dismiss on the incident.
- A "Suspected" filter on the incidents list.
- New **Dismissals** page with log and review tabs.

The full approvals and incident-page layout stays in Sprint 4.

---

## 13. Cross-cutting

### 13.1 Configuration (`.env`, no defaults in code)

**Kafka:**
- `KAFKA_BOOTSTRAP_SERVERS`
- `SIGNALS_RAW_TOPIC`, `SIGNALS_NORM_TOPIC`, `SIGNALS_DLQ_TOPIC`, `CANDIDATES_TOPIC`

**Connector:**
- **Which environments to read:** `RITESYNC_LOKI_ENVIRONMENTS=DEV`, a comma-separated list of environment keys (G15). DEV only for now.
- **Per listed environment `<ENV>`**, read through `SourceSettings` (G17). Every listed environment must have all of these, or start-up stops and names the missing one:
  - `RITESYNC_<ENV>_LOKI_URL`, e.g. `http://dev-host:3100`;
  - `RITESYNC_<ENV>_LOKI_SELECTOR`, e.g. `{job="rite-sync"}`;
  - `RITESYNC_<ENV>_LOKI_AUTH`: `none`, `bearer` or `basic` (`none` on DEV today);
  - `RITESYNC_<ENV>_LOKI_TENANT` (empty for none);
  - `RITESYNC_<ENV>_LOKI_TOKEN_FILE` (empty when auth is `none`);
  - `RITESYNC_<ENV>_GRAFANA_URL`, e.g. `http://dev-host:3001`.
- **Example:** `RITESYNC_LOKI_ENVIRONMENTS=DEV` plus the six `RITESYNC_DEV_*` settings reads DEV only. Adding `SIT` to the list and its six settings adds SIT.
- The hosts you gave (Loki on 3100, Grafana on 3001) go in your local `.env` only. `.env.example` is committed, so it carries placeholders such as `http://dev-host:3100`; real hosts stay out of the repository.
- `SETTINGS_SOURCE=env`. A later phase adds the value `database`.

**Detection:**
- `DETECTION_CONFIDENCE_THRESHOLD=0.75`
- `DETECTION_AGENT_TIMEOUT_SECONDS=30`
- `ANOMALY_PERSIST_MINUTES=10`
- `ANOMALY_GROUP_MINUTES=30`
- `ANOMALY_STORM_PER_HOUR=10`
- `RATE_SPIKE_FACTOR=3`
- `SILENCE_SECONDS=120`
- `NEW_ERROR_LOOKBACK_HOURS=24`

**Model:**
- `LLM_PROVIDER=stub`
- `LLM_BASE_URL`, `LLM_MODEL`, `LLM_API_KEY_FILE`
- `LLM_TIMEOUT_SECONDS=20`
- All of these are read through `ModelSettings` (G17).

**Knowledge base:**
- `KB_URL`, `KB_TOKEN_SIGNING_KEY_FILE`
- `KB_TIMEOUT_SECONDS=3`
- `KB_RITESYNC_PRODUCT_ID`

`EVENT_CONSUMER_ENABLED` becomes `true` in `.env.example`, because Kafka is now always there. `REDPANDA_KAFKA_PORT` and `REDPANDA_CONSOLE_PORT` become `KAFKA_PORT` and `KAFKA_UI_PORT`.

### 13.2 Audit events added
`CANDIDATE_RAISED`, `DETECTION_DECIDED`, `CANDIDATE_DISMISSED`, `INCIDENT_CONFIRMED`, `SUSPECTED_DISMISSED`, `DISMISSAL_REVIEWED`. Each candidate entry carries the ids of its evidence signals, which is how "signal" reaches the ledger (G14).

### 13.3 Metrics added
- `aegis_signals_total{stage}`, `aegis_signals_dlq_total{reason}`
- `aegis_ingest_lag_seconds`
- `aegis_candidates_total{kind,match}`
- `aegis_detection_decision_seconds{decided_by}`
- `aegis_detection_decisions_total{outcome,decided_by}`
- `aegis_detection_fallback_total{reason}`
- `aegis_llm_calls_total{task,outcome}`, `aegis_llm_latency_seconds`

The existing `aegis_detection_to_incident_seconds` now measures from the first evidence line. Prometheus starts scraping `backend`, `worker` and `signals`, which fixes today's gap. The SLO rule is renamed to the metric the backend actually emits.

### 13.4 Security
- **Data leaving the network:** none. Logs are redacted before Kafka and before the model; the model is on-premises (BR-AI-01).
- **Connector:** read-only, with a GET-only credential.
- **Agent:** has no tool that changes anything outside Aegis.

---

## 14. Testing and evaluation (P1-09, P2-07, P2-08)

- **Replay harness (P1-09).** `make replay CASE=f01` publishes a recorded fixture into `signals.raw.ritesync` for `LOCAL_STACK` with `injected=true`, keeping relative timing (or `--fast`). There is one case per POC rule, one unknown anomaly (an error no catalog fault describes), one noise case, a clean day, and a model-off run. Fixtures are recorded from DEV's Loki, which the connector can read today.
- **CI** (no model; the stub only):
  - every rule fires on its fixture and stays silent on the clean day;
  - every anomaly check fires on its fixture;
  - **fallback recall: with the agent forced off, every known-fault fixture opens within the time budget**;
  - schema contract tests;
  - validation negatives: invented evidence id, unknown rule, bad entity, duplicate;
  - the Suspected workflow branch on the time-skipping test server;
  - redaction zero-leak corpus.
- **Detection evaluation (P2-07, G16).** `make eval-detection` runs the agent over the D7 labelled set against the D4 endpoint. It reports precision, recall and per-check confusion, and the run fails if precision is below 0.9 or any known fault is missed counting the fallback. The report is committed under `project-docs/p3-incident-to-solution/eval/`.
- **Shadow comparison week (P2-08).** For one week on live DEV logs, every candidate group gets both decisions:
  - the agent's, which acts;
  - the fallback's, recorded with `shadow=true`.

  `make shadow-report` lists agreements, extra incidents the agent found, dismissals the fallback would have opened, and a confidence histogram to tune the 0.75 threshold.

---

## 15. Stories and order

Sizes are the source plan's story points.

| # | Story | Pts | Depends on | Waits on |
|---|---|---|---|---|
| 1 | P1-02 Event schemas, topics, Kafka (replacing Redpanda) in the base stack, configuration interfaces (G17) | 2 | — | — |
| 2 | Shared redaction package (G3), part of P1-01 | — | — | — |
| 3 | P1-01 Ingest: KafkaSink, connector in `signals` (environments from `.env`, DEV for now), mapping, dead-letter topic | 5 | 1, 2 | Product components for the selector (§17) |
| 4 | P1-06 Incident creation: fields, evidence, U01/U02, Detection panel | 3 | — | — |
| 5 | P1-03 Pre-filter, catalog `detection` blocks, pack sync from the kb catalog | 5 | 1 | — (starts with F01) |
| 6 | P1-09 Replay harness | 2 | 3 | — (DEV samples, recorded through story 3) |
| 7 | P1-05 Rule-free checks and `learn` | 5 | 1 | — (7 days of DEV history in its Loki) |
| 8 | P1-07 DetectionWorkflow and the fallback | 3 | 4, 5 | — |
| 9 | P1-08 LLM gateway with stub | 5 | 2 | D4 for the real endpoint |
| 10 | P1-04 POC rules, fixtures, clean day | 5 | 5, 6 | D1, D6 |
| | **Sprint 1 exit:** rules and rule-free checks raise candidates from logs; known faults open with evidence within 60 s through the fallback | **35** | | |
| 11 | P2-03 Suspected state, Confirm and Dismiss | 3 | 4 | — |
| 12 | P2-01 Detection agent | 8 | 8, 9 | D4 |
| 13 | P2-04 Unknown-anomaly path, priority, storm | 5 | 7, 8 | — |
| 14 | P2-05 Timeout and outage handling | 2 | 12 | — |
| 15 | P2-06 Dismissal log and weekly review | 2 | 12 | — |
| 16 | P2-07 Detection evaluation | 3 | 12 | D7 (Teja, in progress) |
| 17 | P2-08 Shadow comparison week | 2 | 12, 15 | — (on DEV) |
| 18 | P2-02 kb in the stack, backend client, catalog with `detection` blocks indexed | 3 | 4 | — |
| | **Sprint 2 exit:** the agent decides known faults, unknown anomalies and noise; precision ≥ 0.9; the fallback still covers known faults with the model off | **25** | | |

With P2-02, Sprint 2 is the plan's 28 points. Story 18 can run in parallel from the start of Sprint 2; story 12's `search_rules` needs it.

**What can start now:**
- Every Sprint 1 story except 10. Story 10 needs the POC faults' `detection` blocks written into the kb catalog, from real DEV lines.
- Story 9 runs on the stub until you give the model endpoint.
- Story 16 waits for Teja's labelled set.

---

## 16. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| DEV's logs are partly simulated (simulator, mock Fusion) and real faults are rare | Few natural incidents to show; precision measured on little data | Recorded-fault replay (P1-09); controlled faults on DEV with the RiteSync team; Teja's labelled set (D7). Add SIT to the list when it is reachable. |
| Hosts reached over plain HTTP on public addresses | Log lines readable in transit | Read-only GET only, no credentials in URLs, and redaction before Kafka. Ask RiteSync for TLS or a private route before go-live. |
| RiteSync log format differs from the sample | Mapping and rules need rework | The mapping lives in one file (G4). Ask for two sample lines per component in week 1. |
| D4 late, or the model is slow on CPU | Agent misses 30 s; everything takes the fallback | The fallback keeps AC1 and AC5. A single model call (G12) and a token cap keep latency low. Measure in the shadow week. |
| Drain floods "new error types" in week 1 | Candidate noise, agent load | 24 h learning, volume floor, grouping per component per 30 min, storm incident |
| Agent dismisses a real fault | Missed incident | G8 for known faults. Weekly review. Missed cases go into the eval set. |
| Kafka adds operational weight | Another thing to run | One broker in KRaft mode, a stack the team already knows. Topic retention 24 h for raw and 7 days for normalised. |
| Workflow change on long-lived incidents | In-flight incidents break | The Suspected branch sits behind `workflow.patched()`, tested with a workflow started before the patch |

---

## 17. Needs input

| From | What | Needed by |
|---|---|---|
| **You** | Approve G1–G17, including the **containers** in G1, G2 and G11. F01 following the kb catalog ("502 Bad Gateway on one table") was confirmed 14 Oct. | Before building |
| **You** | The model endpoint (D4), for your local `.env` | Start of Sprint 2 |
| **You / IT** | Network access to **SIT's Loki**, when SIT is added. It timed out from this machine. | Later; not blocking |
| RiteSync team | Which `rite-sync` components are the product (vs. Sentinel, simulator and mocks), for the selector. The `error_code` and `event` of a BIP 502, for F01. | Story 3 (selector), story 10 (F01) |
| RiteSync team + Aegis (**D1**) | Which 3–5 catalog faults are the POC rules. Their `detection` blocks are written into the kb catalog from real DEV lines, plus freshness expectations per table. | Story 10 |
| Teja (**D7**, in progress) | 2–3 days of test logs labelled real fault or noise | Start of Sprint 2 |
