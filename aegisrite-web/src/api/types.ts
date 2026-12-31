/* The API's shapes (aegisrite-service app/schemas), as the backend repo's console had them, plus the console APIs'
   (story M-09, M-11). Keep in step with the backend's schemas. */

export type EnvMode = "shadow" | "supervised" | "autonomous";

export interface Environment {
  key: string;
  display_order: number;
  mode: EnvMode;
}

export interface Product {
  id: string;
  key: string;
  name: string;
  environments: Environment[];
}

export type Priority = "CRITICAL" | "HIGH" | "MEDIUM" | "LOW";
export type Tier = "auto" | "approve" | "human" | "investigate";
export type IncidentState =
  | "OPEN"
  | "SUSPECTED"
  | "LOGGED_ONLY"
  | "HELD"
  | "AWAITING_APPROVAL"
  | "EXECUTING"
  | "HEALING"
  | "AWAITING_DBA"
  | "RESYNC_WINDOW"
  | "INVESTIGATING"
  | "FAILED"
  | "AWAITING_CODE_FIX"
  | "VERIFYING"
  | "RESOLVED"
  | "CLOSED";
export type Outcome =
  | "pending"
  | "would_run"
  | "would_request_approval"
  | "no_automatic_action"
  | "held"
  | "awaiting_approval"
  | "rejected"
  | "expired"
  | "refused"
  | "precondition_failed"
  | "running"
  | "ran_verified"
  | "ran_failed"
  | "in_hand";

export type CloseReason =
  | "fault_cleared"
  | "closed_by_user"
  | "migrated"
  | "approval_rejected"
  | "action_verified"
  | "dismissed"
  | "manual_fix";

export interface Incident {
  id: string;
  incident_key: string;
  source_event_id: string;
  rule_id: string;
  product: string;
  environment: string;
  entity: string;
  title: string;
  summary: string;
  priority: Priority;
  tier: Tier;
  status: IncidentState;
  outcome: Outcome;
  close_reason: CloseReason | null;
  diagnostic_pack: Record<string, unknown>;
  detection_count: number;
  first_seen_at: string;
  last_seen_at: string;
  closed_at: string | null;
  duration_seconds: number;
  created_at: string;
  updated_at: string;
  /** How the detection was decided (Phase 3): a known fault, or an unknown one (`new_anomaly`), from the agent or the fallback. */
  classification: Classification | null;
  /** The Detect agent's confidence, 0 to 1; null when the fallback or the API decided. */
  confidence: number | null;
  reasoning: string | null;
  decided_by: DecidedBy;
  /** Who an incident no known fault explains was routed to (story 23). */
  owner?: string | null;
  owner_contact?: string | null;
  /** A short title taken from the Diagnosis once there is one; `title` is the detection's own. */
  display_title?: string | null;
  detection_title?: string;
  /** Why a Logged only incident got no fix (one sentence from the Decision); only on the detail route. */
  logged_only_reason?: string | null;
}

export type Classification = "known_fault" | "new_anomaly";
export type DecidedBy = "agent" | "fallback" | "api";

/** One log line behind a detection (diagnostic_pack.evidence). */
export interface EvidenceLine {
  time: string;
  line: string;
  level?: string;
  component?: string;
  request_id?: string;
  signal_id?: string;
}

/** An incident a storm row folded in (group=storm). */
export interface StormMember {
  id: string;
  rule_id: string;
  entity: string;
  title: string;
  /** The diagnosis's title once there is one. */
  display_title?: string | null;
  status: string;
  priority: Priority;
  detection_count: number;
  first_seen_at: string;
  last_seen_at: string;
}

export interface IncidentListItem extends Incident {
  /** How often it was seen (the detection count), and the count per hour over the last 24 hours, oldest first. */
  occurrences?: number;
  occurrence_series?: number[];
  /** On a storm row with group=storm: the incidents folded into it and their components. */
  members?: StormMember[];
  affected_components?: string[];
  /** The resolution record still needs categorising (decision D5). */
  needs_review: boolean;
  /** The latest Oversight watch of a code fix: watching, closed, reopened or flagged; null when no fix was watched. */
  watch_status?: "watching" | "closed" | "reopened" | "flagged" | null;
  /** When that watch ends (ISO). */
  watch_until?: string | null;
}

export interface IncidentFilters {
  product?: string;
  environment?: string;
  scope: "environment" | "all";
  state: "open" | "suspected" | "closed" | "watching" | "all";
  priority?: Priority;
  tier?: Tier;
  review?: "needs_review";
}

/** Events of the Diagnose, Planning and Verify agents, and of fix records (Aegis v2). The service sends them in UPPER_CASE; lower case is accepted too. */
export type NewEventType =
  | "DIAGNOSE_STARTED"
  | "DIAGNOSE_COMPLETED"
  | "DIAGNOSE_TIMED_OUT"
  | "PLAN_PROPOSED"
  | "CODE_CHANGE_NEEDED"
  | "NO_PLAN"
  | "REPLAN_REQUESTED"
  | "PLANNING_ROUNDS_EXHAUSTED"
  | "VERIFY_STARTED"
  | "VERIFY_PASSED"
  | "VERIFY_FAILED"
  | "VERIFY_RETRY"
  | "VERIFY_GAVE_UP"
  | "FIX_RECORD_DRAFTED"
  | "FIX_RECORD_APPROVED"
  | "FIX_RECORD_REJECTED";

export interface IncidentEvent {
  seq: number;
  type:
    | "DETECTED"
    | "DETECTION_GROUPED"
    | "DECISION_RECORDED"
    | "HELD"
    | "RELEASED"
    | "CLOSED"
    | "RESOLUTION_RECORDED"
    | "RESOLUTION_CATEGORISED"
    | "APPROVAL_REQUESTED"
    | "APPROVAL_DECIDED"
    | "APPROVAL_ESCALATED"
    | "APPROVAL_EXPIRED"
    | "APPROVAL_CANCELLED"
    | "ACTION_STARTED"
    | "ACTION_SUCCEEDED"
    | "ACTION_FAILED"
    | "ACTION_REFUSED"
    | "RESOLVED"
    | "CONFIRMED"
    | "SOLUTION_PROPOSED"
    | "SOLUTION_REJECTED"
    | "INCIDENT_ROUTED"
    | "PLAN_REQUESTED"
    | "MANUAL_TAKEN"
    | NewEventType
    | Lowercase<NewEventType>;
  occurred_at: string;
  actor: string;
  actor_type: "user" | "system";
  data: Record<string, unknown>;
}

export type GateOutcome = "HOLD" | "SHADOW" | "NEEDS_APPROVAL" | "NO_ACTION" | "RUN";

export interface GateResult {
  outcome: GateOutcome;
  check: number;
  reason: string;
}

export interface Decision {
  id: string;
  decision_seq: number;
  /** One of AGENT_KEYS, or a legacy key (detection, solution, remediation, ai) on rows written before the rename: show it through canonicalAgentKey(). */
  agent_key: string;
  action_code: string | null;
  entity: string;
  phase: "proposal" | "pre_execution";
  outcome: GateOutcome;
  check_no: number;
  reason: string;
  /** In Shadow, what checks 5-10 would have decided (decision D3). */
  would_be: GateResult | null;
  policy_version: string;
  input: Record<string, unknown> | null;
  input_digest: string | null;
  evaluated_at: string;
  latency_ms: number;
  /** Aegis v2: the Planning agent's answer and its round; the same fields as a Plan. Null/absent on older rows. */
  fit?: PlanFit | null;
  plan_kind?: PlanKind | null;
  code_change?: string | null;
  no_plan_reason?: string | null;
  fit_score?: number | null;
  tier?: Tier | null;
  round?: number;
  instruction?: string | null;
}

export type ResolutionCategory =
  | "false_positive"
  | "self_cleared"
  | "fixed_manually"
  | "duplicate"
  | "not_actionable";

export interface Resolution {
  id: string;
  incident_id: string;
  rule_code: string;
  entity: string;
  resolution_type: "none" | "action" | "code_fix" | "manual";
  action_code: string | null;
  outcome: string;
  verified: boolean;
  shadow: boolean;
  close_reason: string;
  review_status: "needs_review" | "categorised" | "not_required";
  category: ResolutionCategory | null;
  category_note: string | null;
  categorised_by: string | null;
  categorised_at: string | null;
  knowledge_eligible: boolean;
  opened_at: string;
  closed_at: string;
  time_to_close_seconds: number;
}

export interface CatalogAction {
  code: string;
  name: string;
  description: string;
}

export interface Killswitch {
  on: boolean;
  reason: string;
  changed_by: string;
  changed_at: string;
}

export interface KillswitchReleased {
  killswitch: Killswitch;
  incidents_signalled: number;
}

export type ApprovalState = "pending" | "approved" | "rejected" | "expired" | "cancelled";

/** One step of an approved plan: its exact call and its precondition when requested. */
export interface ApprovalPlanStep {
  step: number;
  code: string;
  name: string;
  parameters: Record<string, unknown>;
  preview: string;
  call: { method: string; url: string };
  precondition: string;
  precondition_ok: boolean | null;
  precondition_reason: string | null;
  verification: string;
  rollback: string;
  affected_systems: string[];
  /** The kinds of box the step changes, and the boxes on the environment's map it touches (story M-09). */
  affects?: string[];
  boxes?: string[];
}

/** A request for a person to approve an action, or a plan of several (BRD 6.5, story 21). */
export interface PlanFit {
  checked: boolean;
  /** How sure the model is that the plan fits, 0 to 1; below `threshold` the plan is doubtful. */
  confidence?: number;
  threshold?: number;
  verdict?: "fits" | "doubtful";
  reasoning?: string;
  concerns?: string[];
  model?: string | null;
  /** Why it wasn't checked: no_model, model_down, timeout, invalid... */
  skipped?: string;
}

export interface Approval {
  id: string;
  incident_id: string;
  product: string;
  environment: string;
  action_code: string;
  entity: string;
  parameters: Record<string, unknown>;
  /** The exact call that runs if approved (BR-APR-01). */
  preview: {
    method?: string;
    url?: string;
    action?: string;
    parameters?: Record<string, unknown>;
    idempotency_key?: string;
    affected_systems?: string[];
    boxes?: string[];
    rollback?: string;
  };
  /** The fault (null for an unknown fault) and the solution shown, in a line (story 28). */
  rule_id?: string | null;
  solution_summary?: string | null;
  solution_source?: "agent" | "catalog" | "unavailable" | null;
  /** Every step this one approval covers, in order (story 21); null before plans. */
  plan?: ApprovalPlanStep[] | null;
  /** Whether the plan fits the incident, as the Planning agent's model judged it (story R-01). */
  fit?: PlanFit | null;
  gate_check: number;
  gate_reason: string;
  precondition_ok: boolean | null;
  precondition_reason: string | null;
  precondition_checked_at: string | null;
  requested_by: string;
  raised_by: string | null;
  requested_at: string;
  state: ApprovalState;
  decided_by: string | null;
  decided_at: string | null;
  decision_reason: string | null;
  /** What the person who rejected it told Planning to do next (Aegis v2). */
  decision_instruction?: string | null;
  escalate_at: string;
  escalated_at: string | null;
  expires_at: string;
  incident_key: string | null;
  incident_title: string | null;
  priority: Priority | null;
}

export interface ApprovalDecided {
  approval: Approval;
  /** False when the decision was accepted but not yet recorded. */
  settled: boolean;
}

export type ActionRunStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "failed"
  | "refused"
  | "precondition_failed"
  | "abandoned";

/** One attempt to run an incident's action. */
export interface ActionRun {
  id: string;
  incident_id: string;
  attempt: number;
  approval_id: string | null;
  action_code: string;
  product: string;
  environment: string;
  entity: string;
  parameters: Record<string, unknown>;
  idempotency_key: string;
  status: ActionRunStatus;
  reason: string | null;
  pre_execution_decision_id: string | null;
  call_attempted_at: string | null;
  execution_id: string | null;
  started_at: string | null;
  finished_at: string | null;
  detail: Record<string, unknown> | null;
  note: string | null;
  created_at: string;
}

/** An agent's controls in one scope; null product or environment means all of them. */
export interface AgentControl {
  product: string | null;
  environment: string | null;
  paused: boolean;
  forced_shadow: boolean;
  allow_list: string[];
  updated_by: string;
  updated_at: string;
}

export interface DetectionAccepted {
  event_id: string;
  workflow_id: string;
  grouping_key: string;
}

export interface AuditBlock {
  id: string;
  sequence_number: number;
  timestamp: string;
  event_type: string;
  /** Who acted. Empty only on blocks written before actors were recorded. */
  actor: string | null;
  actor_type: "user" | "system" | null;
  target_type: string | null;
  target_id: string | null;
  reason: string | null;
  payload: Record<string, unknown>;
  hash_version: number;
  prev_hash: string;
  block_hash: string;
}

export interface AuditVerification {
  valid: boolean;
  total_blocks: number;
  tip_hash: string | null;
  corrupted_sequence: number | null;
  verification_message: string;
}

/** A past incident like this one, with why it matched (story 24). */
export interface SimilarIncident {
  ref: string;
  title: string | null;
  summary: string;
  /** knowledge_base, database (Aegis's own incidents) or catalog (the pack's past fixes). */
  source: string;
  score: number | null;
  reasons: string[];
  outcome: string | null;
  root_cause: string | null;
  action_code: string | null;
  /** An Aegis incident: its id, for a link. */
  incident_id: string | null;
  /** A knowledge-base document's link, when it has one. */
  url: string | null;
  /** Seeded from the error document, not a recorded incident (story 20). */
  seeded: boolean;
  /** The earlier incident's environment and when it was last seen. */
  environment: string | null;
  last_seen_at: string | null;
}

/** Earlier incidents from Aegis's own history, never the knowledge base's examples. */
export interface SimilarIncidents {
  incidents: SimilarIncident[];
  note: string | null;
}

/** A passage a solution cites, with what it says (story 26). */
export interface SolutionCitation {
  id: string;
  kind: string;
  ref: string;
  title: string | null;
  content?: string;
}

/** One step of what a solution recommends, with its parameters. */
export interface RecommendedStep {
  code: string;
  parameters: Record<string, unknown>;
  preview: string;
  /** An unknown anomaly's catalog option: proposed only when a person asks (G40). */
  needs_approval?: boolean;
}

/** What else the incident touches, worked out by the Diagnose agent without a model (Aegis v2). */
export interface SolutionScope {
  /** `relation`: "origin" (the incident's own box), "linked", or "linked (<label>)". */
  affected_boxes: { box_id: string; name: string; kind: string; relation: string }[];
  /** `incident_id` is a uuid string. */
  related_incidents: { incident_id: string; title: string; status: string; component: string | null; reason: string }[];
  /** A suggestion for people: nothing is merged automatically. */
  suggested_merge: { incident_id: string; reason: string } | null;
}

/** An incident's suggested solution, one version (story 22, G24). */
export interface Solution {
  id: string;
  incident_id: string;
  version: number;
  /** agent: drafted and validated; catalog: the workaround, the AI explanation unavailable. */
  source: "agent" | "catalog" | "unavailable";
  cause: string;
  steps: string[];
  risks: string[];
  confidence: number | null;
  citations: SolutionCitation[];
  recommended_plan: RecommendedStep[];
  validation: { check: string; ok: boolean; detail: string | null }[];
  thin_evidence: boolean;
  rejected: boolean;
  note: string | null;
  path: string;
  /** The investigation path's findings (story 23). */
  investigation: {
    timeline: string[];
    likely_causes: { cause: string; evidence: string[] }[];
    tool_calls: { tool: string; reason: string; found: string }[];
  } | null;
  /** Aegis v2: the boxes and incidents this one touches. Absent from older versions. */
  scope?: SolutionScope | null;
  /** Planning went ahead before Diagnose finished. */
  diagnose_timed_out?: boolean;
  model: string | null;
  latency_ms: number;
  created_at: string;
}

export type PlanKind = "action_plan" | "code_change_needed" | "no_plan";

/** One step of a proposed plan (GET /incidents/{id}/plans). `name` is the action's name; show it when present. */
export interface PlanStep {
  code: string;
  name: string | null;
  parameters: Record<string, unknown>;
  preview: string | null;
  /** What the gate said about this step. */
  outcome: string | null;
}

/**
 * One proposal of the Planning agent for an incident (GET /incidents/{id}/plans), oldest first by round then
 * decision order. A round can hold several proposals (a quiet-window re-check, a manual repropose): group them
 * with `groupRounds`.
 */
export interface Plan {
  /** 1 for the first plan; each rejection with an instruction starts the next round. */
  round: number;
  decision_id: string;
  /** The order proposals were made in, across rounds. */
  decision_seq: number;
  plan_kind: PlanKind;
  /** The action steps, for an action plan. */
  steps: PlanStep[];
  code_change: string | null;
  no_plan_reason: string | null;
  /** How well the plan fits the incident, 0 to 1. */
  fit_score: number | null;
  tier: Tier | null;
  /** What the person who rejected the last round's plan told Planning to do. */
  instruction: string | null;
  outcome: string;
  fit: PlanFit | null;
  created_at: string;
}

export type FeedbackVerdict = "accept" | "edit" | "reject";

/** A person's Accept, Edit or Reject on a solution version (G32). */
export interface SolutionFeedback {
  id: string;
  incident_id: string;
  version: number;
  verdict: FeedbackVerdict;
  edited_text: string | null;
  note: string | null;
  expected_plan: string[] | null;
  given_by: string;
  given_at: string;
}

/** One message of talking the solution through with the agent (story 27a, G36). */
export interface ChatMessage {
  id: string;
  incident_id: string;
  seq: number;
  role: "person" | "agent";
  text: string;
  tool_calls: { tool: string; digest: string }[];
  /** The solution version the conversation led to, once it did. */
  solution_version: number | null;
  given_by: string;
  created_at: string;
}

/* ------------------------------------------------------------------ agents (app/schemas/agent.py) */
/** The Detect agent's mode in an environment, set by an Admin on its card. */
export type DetectionMode = "off" | "shadow" | "live";

export interface EnvironmentDetectionMode {
  product: string;
  environment: string;
  mode: DetectionMode;
}

export type AgentStatus = "running" | "no_model" | "degraded" | "not_deployed" | "planned";

export interface Agent {
  key: string;
  name: string;
  identity: string;
  kind: string;
  autonomy_max: string;
  status: AgentStatus;
  last_heartbeat_at: string | null;
  decisions_24h: number;
  description: string;
  triggered_by: string;
  tools: string[];
  guardrails: string[];
  uses_model: boolean;
  ai_model_id: string | null;
  ai_model: string | null;
  /** E.g. the Code reviewer sharing the Coding agent's model; saving is never blocked by it. */
  warnings?: string[];
  /** The Detect agent's mode in each environment; null for the other agents. */
  modes?: EnvironmentDetectionMode[] | null;
}

/* ------------------------------------------------------------------ the System Map (app/schemas/system_map.py) */
export interface Readiness {
  need: "log" | "actions" | "notify";
  label: string;
  without: string;
  given_by: string[];
}

/* Verify and fix records (Aegis v2: GET /incidents/{id}/verification and /fix-records). */
export type VerificationState = "pending" | "checking" | "verified" | "failed" | "not_started";
export type VerificationCheckKind = "rule_quiet" | "probe" | "database";
export type VerificationCheckStatus = "ok" | "failed" | "not_applicable" | "pending";

export interface VerificationCheck {
  name: string;
  kind: VerificationCheckKind;
  status: VerificationCheckStatus;
  detail: string;
}

export interface Verification {
  state: VerificationState;
  /** 1, or 2 after Verify found the fault still there and Diagnose ran again. */
  attempt: 1 | 2;
  window_seconds: number;
  started_at: string | null;
  ends_at: string | null;
  finished_at: string | null;
  checks: VerificationCheck[];
  next: "resolved" | "retry_diagnose" | "waiting_for_people" | null;
}

export type FixRecordStatus = "pending" | "approved" | "rejected";

export interface FixRecord {
  id: string;
  incident_id: string;
  incident_ref: string;
  product: string;
  environment: string;
  title: string;
  root_cause: string;
  resolution: string;
  resolution_type: "action" | "manual";
  verification_outcome: string;
  actions: string[];
  drafted_by: "verify" | "fallback";
  drafted_at: string;
  status: FixRecordStatus;
  decided_by: string | null;
  decided_at: string | null;
  decision_reason: string | null;
  /** Whether an approved record has reached the knowledge base. */
  kb_pushed: boolean;
}

/* Oversight and Audit reports (Aegis v2): the Oversight agent reviews every decision; the Audit agent reviews a sample on an interval. */
export type OversightVerdict = "ok" | "concern" | "serious";
/** Who made the decision reviewed: an agent, the decision gate, or a person. */
export type OversightAgent = "detect" | "diagnose" | "planning" | "verify" | "gate" | "person";
export type OversightDecisionKind = "detection" | "diagnosis" | "plan" | "gate" | "approval" | "rejection" | "verify" | "other";
export type HumanVerdict = "agreed" | "disagreed";

export interface OversightReview {
  id: string;
  reviewed_at: string;
  product: string;
  environment: string;
  incident_id: string | null;
  incident_ref: string | null;
  agent: OversightAgent;
  decision_kind: OversightDecisionKind;
  decision_summary: string;
  audit_block_id: string | null;
  verdict: OversightVerdict;
  reason: string;
  model: string | null;
  human_verdict: HumanVerdict | null;
  human_by: string | null;
  human_at: string | null;
  human_note: string | null;
}

export interface OversightSummary {
  backlog: number;
  reviewed_24h: number;
  ok_24h: number;
  concern_24h: number;
  serious_24h: number;
  unreviewed_serious: number;
  cap_per_hour: number;
  paused: boolean;
  has_model: boolean;
}

export type AuditReportStatus = "complete" | "partial";

export interface AuditReport {
  id: string;
  period_start: string;
  period_end: string;
  created_at: string;
  sample_size: number;
  findings_count: number;
  summary: string;
  status: AuditReportStatus;
}

export interface AuditFinding {
  severity: "info" | "concern" | "serious";
  title: string;
  detail: string;
  incident_ids: string[];
  audit_block_ids: string[];
}

export interface AuditSampleRow {
  incident_id: string;
  incident_ref: string;
  outcome: string;
  note: string;
}

export interface AuditReportDetail extends AuditReport {
  findings: AuditFinding[];
  sample: AuditSampleRow[];
}

/* ------------------------------------------------------------------ the code-fix path (SDLC service)
   Aegis's read-only context endpoints on an incident (GET /incidents/{id}/code and its parts). The steps, questions,
   diff and findings are the SDLC service's own shapes (contracts/sdlc-service.v1.yaml), passed through. */

/** The SDLC work item's status. */
export type CodeWorkStatus =
  | "SUBMITTING"
  | "SUBMIT_FAILED"
  | "RECEIVED"
  | "ACCEPTED"
  | "REJECTED"
  | "PRE_QA"
  | "ENVIRONMENT_ISSUE"
  | "NOT_REPRODUCIBLE"
  | "NEEDS_INFO"
  | "CODING"
  | "PR_OPEN"
  | "DONE"
  | "MERGED"
  | "DEPLOYING"
  | "POST_QA"
  | "RESOLVED"
  | "CLOSED"
  | "FAILED"
  | "CANCELLED";

/** The approval behind the code fix. */
export interface CodeApproval {
  approval_id: string;
  approver: string;
  requester: string;
  reason: string;
  approved_at: string;
}

/** The question the coding agent is waiting on. */
export interface CodeOpenQuestion {
  id: string;
  question: string;
  stage: string | null;
  asked_at: string | null;
  reminder: boolean;
}

/** Aegis's CodeFixSummary (GET /incidents/{id}/code). */
export interface CodeWork {
  incident_id: string;
  /** The SDLC service's id; null until it answered (the first send can be retrying). */
  work_item_id: string | null;
  status: CodeWorkStatus;
  /** The rework round, 1 to max_rounds (3). */
  round: number;
  max_rounds: number;
  /** No test could reproduce the fault; the fix went ahead without a failing test. */
  not_reproduced: boolean;
  not_reproduced_reason: string | null;
  /** The merge request (a pull request on GitHub); null until it is opened. */
  mr_url: string | null;
  /** The same link under the contract's name, and its number, for "View on GitHub" (the merge is decided in GitHub's review). */
  pr_url?: string | null;
  pr_number?: number | null;
  /** The pull request that reverts the merged fix, once a person asked for it (never merged by Aegis); null or absent before. */
  revert_pr_url?: string | null;
  revert_pr_number?: number | null;
  approval: CodeApproval;
  repository: string;
  base_branch: string;
  open_question: CodeOpenQuestion | null;
  end_reason: string | null;
  end_detail: string | null;
  /** The change summary of done and merged: plan, test files, change summary, files. */
  summary: Record<string, unknown> | null;
  /** Sending to the service: tries so far, why the last one failed, when the next one is due. */
  attempts: number;
  last_error: string | null;
  next_attempt_at: string | null;
  work_item_count: number;
  created_at: string;
  updated_at: string;
  /** Oversight's watch after the fix was resolved; null (or absent) before that. */
  watch?: CodeWatch | null;
}

export type CodeWatchStatus = "watching" | "closed" | "reopened" | "flagged";

/** Oversight's 7-day watch of a resolved fix. */
export interface CodeWatch {
  status: CodeWatchStatus;
  started_at: string;
  watching_until: string;
  check_every_seconds: number;
  checks_done: number;
  last_check_at: string | null;
  /** What the last check found: `recurred` and a sentence (with the evidence when it recurred). */
  last_check: { recurred?: boolean; sentence?: string; summary?: string; evidence?: string; [k: string]: unknown } | null;
  ended_at: string | null;
  error_signature: string | null;
  merge_sha: string | null;
  pr_url: string | null;
  earlier_reopens: number;
  knowledge_written: boolean;
  ledger_notified: boolean;
  last_error: string | null;
}

export type CodeStepKind = "decision" | "check" | "model_call" | "tool_call" | "event";

/** Where the steps come from: the `step` events Aegis stored (progress lines), or the service's own log. */
export type CodeStepSource = "events" | "service";

/** One entry of the step log. From the service's tamper-evident log, or (default) a stored `step` event: then `id` is
    its position, `kind` is tool_call or decision, `rationale` the model's one-line thought and `input`/`output` hold
    only `{step, tool}` and `{}` (never prompts or tool output). */
export interface CodeStep {
  id: number;
  stage: string;
  round: number;
  kind: CodeStepKind;
  input: Record<string, unknown>;
  rationale: string;
  decision: string;
  output: Record<string, unknown>;
  at: string;
}

/** A question a stage asked, with its answer once given. */
export interface CodeQuestion {
  id: string;
  stage: string;
  round: number;
  question: string;
  asked_at: string;
  answered_at: string | null;
  answer: string | null;
  answered_by: string | null;
}

/** One changed file, as the console shows it. */
export interface CodeDiffFile {
  path: string;
  /** added, modified, deleted or renamed, when the service says. */
  status: string | null;
  additions: number;
  deletions: number;
  /** The file's part of the unified diff: hunks only, no headers needed. */
  patch: string;
}

export interface CodeDiff {
  files: CodeDiffFile[];
  /** The service cut the diff short. */
  truncated: boolean;
}

export type CodeFindingSeverity = "blocker" | "major" | "minor" | "info";

/** One problem found by a scanner or the Reviewer. */
export interface CodeFinding {
  source: string;
  severity: CodeFindingSeverity;
  path: string | null;
  line: number | null;
  message: string;
}

/** The tests that were added and what the Reviewer and scanners found. */
export interface CodeFindings {
  findings: CodeFinding[];
  test_files: string[];
  test_summary: string | null;
}
