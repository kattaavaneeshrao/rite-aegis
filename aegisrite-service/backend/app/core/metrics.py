"""Prometheus metrics (TRD 18.1). The API serves them on /metrics; the worker and the signals
service each on their own port.

Labels never carry entity names or other unbounded values.
"""

from prometheus_client import Counter, Gauge, Histogram

DETECTIONS_RECEIVED = Counter(
    "aegis_detections_received_total",
    "Detection events received, by what happened to them.",
    ["product", "environment", "rule", "result"],  # result: new, grouped, duplicate, rejected
)
DETECTION_TO_INCIDENT = Histogram(
    "aegis_detection_to_incident_seconds",
    "Time from a detection's event time to its incident being recorded (NFR-07: under 60 s).",
    buckets=(1, 2, 5, 10, 20, 30, 45, 60, 90, 120, 300),
)
INCIDENTS_RAISED = Counter(
    "aegis_incidents_raised_total",
    "Incidents raised.",
    ["product", "environment", "rule"],
)
INCIDENTS_CLOSED = Counter(
    "aegis_incidents_closed_total",
    "Incidents closed, by reason.",
    ["product", "environment", "close_reason"],
)
GATE_DECISIONS = Counter(
    "aegis_gate_decisions_total",
    "Decision-gate outcomes, by the check that decided.",
    ["product", "environment", "outcome", "check"],
)
GATE_FAILURES = Counter(
    "aegis_gate_failures_total",
    "Decision-gate calls that failed closed, by reason.",
    ["reason"],
)
GATE_LATENCY = Histogram(
    "aegis_gate_latency_seconds",
    "Time taken by the decision gate.",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5),
)
RESOLUTIONS_CATEGORISED = Counter(
    "aegis_resolutions_categorised_total",
    "Resolution records categorised by people, by category.",
    ["product", "rule", "category"],
)

# Phase 2: approvals and execution.
APPROVAL_TO_CALL = Histogram(
    "aegis_approval_to_call_seconds",
    "Time from a person's approval to the call to the product (TRD 18.2: 95% under 10 s).",
    buckets=(0.5, 1, 2, 3, 5, 7.5, 10, 15, 30, 60),
)
APPROVALS = Counter(
    "aegis_approvals_total",
    "Approval requests, by how they ended.",
    ["product", "environment", "result"],  # requested, approved, rejected, expired, cancelled
)
ACTIONS = Counter(
    "aegis_actions_total",
    "Action attempts, by how they ended.",
    ["product", "environment", "action", "result"],
)
ACTION_REFUSALS = Counter(
    "aegis_action_refusals_total",
    "Actions not called because the gate's last check didn't say RUN, by reason.",
    ["reason"],
)
KILLSWITCH_REFUSALS = Counter(
    "aegis_killswitch_refusals_total",
    "Actions refused at their last check because the kill switch was on.",
)

# Phase 3: signals in (detection plan 13.3).
SIGNALS = Counter(
    "aegis_signals_total",
    "Signals through ingest, by what happened to them.",
    ["product", "environment", "stage"],  # normalised, duplicate, dead_letter
)
SIGNALS_DLQ = Counter(
    "aegis_signals_dlq_total",
    "Signals ingest refused to the dead-letter topic, by reason.",
    ["reason"],  # not_json, not_envelope, not_redacted, unknown_source, no_mapping
)
INGEST_LAG = Histogram(
    "aegis_ingest_lag_seconds",
    "Time from a log line's own time to its signal being normalised (target: under 5 s).",
    buckets=(0.5, 1, 2, 3, 5, 7.5, 10, 15, 30, 60, 120),
)
CANDIDATES = Counter(
    "aegis_candidates_total",
    "Candidates raised, by the check that raised them.",
    ["product", "kind", "match"],  # kind: rule_match, new_error_type, ...; match: full, partial, -
)
DETECTION_DECISIONS = Counter(
    "aegis_detection_decisions_total",
    "Decisions on candidates, by outcome and who decided.",
    ["product", "outcome", "decided_by"],  # outcome: known_fault, new_anomaly, noise, ...
)
DETECTION_FALLBACK = Counter(
    "aegis_detection_fallback_total",
    "Decisions left to the fallback, by why the Detect agent didn't decide.",
    ["reason"],  # paused, not deployed, agent_timeout_or_error, ...
)
DETECTION_DECISION_SECONDS = Histogram(
    "aegis_detection_decision_seconds",
    "Time from a candidate being raised to its decision (the agent has 30 s).",
    ["decided_by"],
    buckets=(0.5, 1, 2, 5, 10, 20, 30, 45, 60, 120),
)
LLM_CALLS = Counter(
    "aegis_llm_calls_total",
    "Calls through the LLM gateway, by outcome: ok, repaired, or why it was unavailable.",
    ["task", "provider", "outcome"],
)
LLM_LATENCY = Histogram(
    "aegis_llm_latency_seconds",
    "Time an LLM gateway call took, both attempts included.",
    ["task", "provider"],
    buckets=(0.25, 0.5, 1, 2, 5, 10, 15, 20, 30),
)
LLM_MODEL_DOWN = Gauge(
    "aegis_llm_model_down",
    "1 while the gateway takes the model as down (outages in a row), so decisions fall back.",
    ["provider"],
)
SOLUTION_SECONDS = Histogram(
    "aegis_solution_seconds",
    "Time the solution step took for an incident, by what it showed (G35).",
    ["source"],  # agent, catalog (the model unavailable or the draft rejected), unavailable
    buckets=(1, 2, 5, 10, 20, 30, 45, 60, 90, 120),
)
SOLUTION_REJECTED = Counter(
    "aegis_solution_rejected_total",
    "Drafts rejected after failing validation twice, by the first check they failed (G35).",
    ["reason"],  # allowed_actions, citations_retrieved, nothing_sensitive
)
KB_CALLS = Counter(
    "aegis_kb_calls_total",
    "Knowledge-base calls by the knowledge tools: ok, empty, or the fallback and why.",
    ["call", "outcome"],  # outcome: ok, empty, timeout, unreachable, error_status, bad_response
)
SIGNAL_SOURCE_UP = Gauge(
    "aegis_signal_source_up",
    "1 while a product environment's connector is reading, 0 while it is failing or stopped.",
    ["product", "environment"],
)
