/* Plain-language wording for incidents and decisions: the backend repo's console's (lib/wording.ts), current with the
   backend's events and reasons. */
import { AGENT_NAMES } from "../agents";
import {
  ActionRunStatus,
  CodeWorkStatus,
  ApprovalState,
  Classification,
  Decision,
  GateOutcome,
  Incident,
  IncidentEvent,
  IncidentState,
  NewEventType,
  Outcome,
  PlanKind,
  ResolutionCategory,
  Tier,
} from "../api/types";

/** A System Map component that stopped answering its probe (diagnostic_pack.probe); null for any other incident. */
export function componentDown(i: Pick<Incident, "diagnostic_pack">): { name: string } | null {
  const probe = i.diagnostic_pack?.probe as { kind?: string; name?: string } | undefined;
  return probe?.kind === "component_down" && probe.name ? { name: probe.name } : null;
}

/** What an incident is about: the component's display name when it is down (never its internal `map-...` id), else the entity. */
export function entityLabel(i: Pick<Incident, "diagnostic_pack" | "entity">): string {
  return componentDown(i)?.name ?? i.entity;
}

/** The platform's rules for problems no catalog fault describes: their incidents are unknown faults. */
const UNKNOWN_FAULT_RULES = new Set(["U01", "U02"]);

type FaultOf = { classification?: Classification | null; rule_id?: string | null };

/** True when no known fault (catalog rule) describes the incident. */
export function isUnknownFault(i: FaultOf): boolean {
  return i.classification === "new_anomaly" || !i.rule_id || UNKNOWN_FAULT_RULES.has(i.rule_id);
}

/** "Known fault F20" or "Unknown fault": what the incident is, in two words and a code. */
export function faultLabel(i: FaultOf): string {
  return isUnknownFault(i) ? "Unknown fault" : `Known fault ${i.rule_id ?? ""}`.trim();
}

/** The title to show: the diagnosis's (the cause, for an unknown fault) once there is one, else the detection's. */
export function incidentTitle(i: { title: string; display_title?: string | null }): string {
  return i.display_title || i.title;
}

/** "F20 · STG_ORDERS" for a known fault on an entity; just the entity for an unknown fault (its U01 code says nothing), the component for one that is down. */
export function ruleAndEntity(i: Pick<Incident, "diagnostic_pack" | "entity" | "rule_id"> & FaultOf): string {
  if (componentDown(i)) return entityLabel(i);
  return isUnknownFault(i) ? i.entity : `${i.rule_id} · ${i.entity}`;
}

/** The incident's classification chip text: "Known fault" or "Unknown fault". */
export function classificationChip(i: FaultOf): string {
  return isUnknownFault(i) ? "Unknown fault" : "Known fault";
}

/** How Aegis is handling it: a component that is down with no automatic action needs a person. */
export function outcomeLabel(i: Pick<Incident, "diagnostic_pack" | "outcome">): string {
  if (componentDown(i) && i.outcome === "no_automatic_action") return "No automatic action - a person needs to look";
  return OUTCOME_LABELS[i.outcome as Outcome] ?? i.outcome;
}

export const STATE_LABELS: Record<IncidentState, string> = {
  OPEN: "Open",
  SUSPECTED: "Suspected",
  LOGGED_ONLY: "Logged only",
  HELD: "Held",
  AWAITING_APPROVAL: "Awaiting approval",
  EXECUTING: "Executing",
  HEALING: "Healing",
  AWAITING_DBA: "Awaiting DBA",
  RESYNC_WINDOW: "Re-sync window",
  INVESTIGATING: "Investigating",
  FAILED: "Failed",
  AWAITING_CODE_FIX: "Waiting for a code fix",
  VERIFYING: "Verifying",
  RESOLVED: "Resolved",
  CLOSED: "Closed",
};

export const OUTCOME_LABELS: Record<Outcome, string> = {
  pending: "Deciding",
  would_run: "Would run",
  would_request_approval: "Would ask approval",
  no_automatic_action: "No automatic action",
  held: "Held",
  awaiting_approval: "Awaiting approval",
  rejected: "Rejected",
  expired: "Approval expired",
  refused: "Refused at last check",
  precondition_failed: "Precondition failed",
  running: "Running",
  ran_verified: "Ran and verified",
  ran_failed: "Ran and failed",
  in_hand: "Being done by hand",
};

export const APPROVAL_STATE_LABELS: Record<ApprovalState, string> = {
  pending: "Awaiting a decision",
  approved: "Approved",
  rejected: "Rejected",
  expired: "Expired",
  cancelled: "Cancelled",
};

export const ACTION_STATUS_LABELS: Record<ActionRunStatus, string> = {
  pending: "Prepared",
  running: "Running on the product",
  succeeded: "Succeeded: verified",
  failed: "Failed",
  refused: "Refused at the last check; not called",
  precondition_failed: "Precondition no longer held; not called",
  abandoned: "Not run",
};

/** Why the gate asked for a person's approval (checks 6-8, decision E2). */
export function approvalWhy(check: number): string {
  switch (check) {
    case 6:
      return "A limit, time window or change freeze applies, so a person must approve";
    case 7:
      return "This environment is Supervised: every action needs a person's approval";
    case 8:
      return "The rule is in the Approve tier: a person must approve";
    default:
      return "A person must approve";
  }
}

/** What the Diagnose agent's tools are called on screen. An unknown tool is shown by its name. */
const TOOL_LABELS: Record<string, string> = {
  log_window: "Log lines",
  component_baseline: "Normal error rate",
  similar_incidents: "Similar incidents",
  search_knowledge: "Knowledge base",
  recent_incidents: "Recent incidents",
  probe_status: "Probe status",
  db_activity: "Database sessions and slow queries",
};

export function toolLabel(tool: string): string {
  return TOOL_LABELS[tool] ?? tool.replace(/_/g, " ");
}

export const PLAN_KIND_LABELS: Record<PlanKind, string> = {
  action_plan: "Runbook action",
  code_change_needed: "Code fix",
  no_plan: "No fix",
};

/** How a box relates to the incident: "origin", "linked", or "linked (<label>)" from the service. */
export function relationLabel(relation: string): string {
  if (relation === "origin") return "where it started";
  return relation.replace(/_/g, " ");
}

/** The service takes an instruction for Planning of 3 to 1000 characters, and a reason or an instruction (or both) to reject. An instruction is 3 to 1000 characters. */
export const INSTRUCTION_MIN = 3;
export const INSTRUCTION_MAX = 1000;

/** What is wrong with an instruction for Planning, or null when it is fine (or left empty). */
export function instructionProblem(instruction: string): string | null {
  const n = instruction.trim().length;
  return n === 0 || (n >= INSTRUCTION_MIN && n <= INSTRUCTION_MAX) ? null : `The instruction needs ${INSTRUCTION_MIN} to ${INSTRUCTION_MAX} characters.`;
}

/** What the service writes as the reason when a person rejects with only an instruction. */
const INSTRUCTION_ONLY_REASON = "Rejected with an instruction for Planning:";

/** The reason a person gave for a rejection: nothing when the service filled it in from the instruction. */
export function givenReason(reason: string | null | undefined, instruction: string | null | undefined): string {
  const text = (reason ?? "").trim();
  return instruction && text.startsWith(INSTRUCTION_ONLY_REASON) ? "" : text;
}

export const TIER_LABELS: Record<Tier, string> = {
  auto: "Auto",
  approve: "Approve",
  human: "Human",
  investigate: "Investigate",
};

export const CATEGORY_OPTIONS: { value: ResolutionCategory; label: string; help: string }[] = [
  { value: "false_positive", label: "False positive", help: "The rule fired, but there was no fault." },
  { value: "self_cleared", label: "Cleared on its own", help: "A real fault that went away without anyone acting." },
  { value: "fixed_manually", label: "Fixed by hand", help: "A person fixed it. Say what was done." },
  { value: "duplicate", label: "Duplicate", help: "The same fault as another incident." },
  { value: "not_actionable", label: "Not actionable", help: "Real, but nobody can or should fix it, such as planned maintenance." },
];

export const CATEGORY_LABELS = Object.fromEntries(
  CATEGORY_OPTIONS.map((option) => [option.value, option.label])
) as Record<ResolutionCategory, string>;

const HOLD_REASONS: Record<string, string> = {
  killswitch: "Held: kill switch is on",
  killswitch_unreadable: "Held: kill switch couldn't be read",
  agent_paused: `Held: the ${AGENT_NAMES.planning} is paused`,
  security_hold: "Held: a security hold is on this entity",
  policy_unavailable: "Held: decision gate unavailable",
  invalid_input: "Held: decision input was invalid",
  execution_disabled: "Not run: execution is switched off in this environment",
  endpoint_unconfigured: "Not run: the environment's map has no Action endpoint",
  signing_key_unavailable: "Not run: Aegis has no key to sign the action with",
  not_approved: "Not run: the action wasn't approved",
  incident_closed: "Not run: the incident had closed",
  invalid_parameters: "Not run: the action's parameters were invalid",
  no_mapped_action: "Not run: the rule maps to no action",
  precondition_failed: "Not run: the precondition no longer held",
};

/** Why an action wasn't called, or failed. */
export function refusalSentence(reason: string | null | undefined): string {
  if (!reason) return "Not run";
  return HOLD_REASONS[reason] ?? reason.replace(/_/g, " ");
}

const CHECK_REASONS: Record<number, string> = {
  0: "Aegis decided without the gate",
  1: "The kill switch overrides everything",
  2: "The agent is paused here",
  3: "A security hold is on the entity",
  4: "Nothing executes in Shadow",
  5: "The action isn't enabled for this agent here",
  6: "A limit, time window or change freeze applies",
  7: "Supervised mode: Auto-tier actions need approval",
  8: "Approve tier: a person must approve",
  9: "Human and Investigate tiers take no automatic action",
  10: "All checks passed",
};

function actionPhrase(actionCode: string | null, actionName?: string): string {
  if (!actionCode) return "the mapped action";
  return actionName ? `${actionCode} ${actionName}` : actionCode;
}

/** What Aegis decided, or in Shadow would have done, in one sentence. */
export function decisionSentence(decision: Decision, tier: Tier, actionName?: string): string {
  if (decision.outcome === "HOLD") return HOLD_REASONS[decision.reason] ?? `Held: ${decision.reason}`;
  if (decision.reason === "no_mapped_action") return "No automatic action: the rule maps to no action";
  const shadow = decision.outcome === "SHADOW";
  const effective: GateOutcome = shadow && decision.would_be ? decision.would_be.outcome : decision.outcome;
  const action = actionPhrase(decision.action_code, actionName);
  if (effective === "RUN") return shadow ? `Would have run ${action}` : `Runs ${action}`;
  if (effective === "NEEDS_APPROVAL") {
    if (shadow) return `Would have requested approval to run ${action}`;
    const check = decision.check_no;
    return check === 5
      ? `No action: ${action} isn't enabled for the ${AGENT_NAMES.planning} here`
      : `Asked a person to approve running ${action}`;
  }
  return tier === "human"
    ? `No automatic action: Human tier, a person ${shadow ? "would apply" : "applies"} the fix`
    : "No automatic action: Investigate tier, investigation only";
}

/** Why the gate decided as it did. */
export function decisionWhy(decision: Decision): string {
  const why = CHECK_REASONS[decision.check_no] ?? decision.reason;
  if (decision.outcome === "SHADOW" && decision.would_be) {
    return `${why}. Outside Shadow: ${CHECK_REASONS[decision.would_be.check] ?? decision.would_be.reason}.`;
  }
  return `${why}.`;
}

const NEW_EVENT_SENTENCES: Record<NewEventType, (data: Record<string, unknown>) => string> = {
  DIAGNOSE_STARTED: () => "Diagnosis started",
  DIAGNOSE_COMPLETED: () => "Diagnosis finished",
  DIAGNOSE_TIMED_OUT: () => "Diagnosis ran out of time; the Decision went ahead without it",
  PLAN_PROPOSED: (data) => (Number(data.round) > 1 ? `Decision: a runbook action was proposed (round ${String(data.round)})` : "Decision: a runbook action was proposed"),
  CODE_CHANGE_NEEDED: (data) => {
    // A person asked for it on an incident that was logged only: say who and why, not what the Decision said.
    if (data.asked_anyway === true) {
      const why = String(data.reason ?? "").trim();
      return `${String(data.requested_by ?? "A person")} asked for a code fix anyway${why ? `: ${why}` : ""}; it waits for someone else to approve it`;
    }
    const what = String(data.code_change ?? data.reason ?? "").trim();
    return `Decision: a code fix is needed; it waits for approval${what ? `: ${what}` : ""}`;
  },
  NO_PLAN: (data) => `Decision: no fix proposed: ${String(data.reason ?? "nothing Aegis can do")}`,
  REPLAN_REQUESTED: (data) => {
    const round = Number(data.round) > 1 ? ` (round ${String(data.round)})` : "";
    return data.instruction ? `A new decision was asked for${round}: ${String(data.instruction)}` : `A new decision was asked for${round}`;
  },
  PLANNING_ROUNDS_EXHAUSTED: (data) =>
    `The Decision stopped after ${data.max_rounds ? `${String(data.max_rounds)} rounds` : "its last round"}; waiting for people`,
  VERIFY_STARTED: (data) => {
    const secs = Number(data.window_seconds);
    return `Verification started a ${secs > 0 ? `${windowLabel(secs)} ` : ""}check`;
  },
  VERIFY_PASSED: () => "Verification found the fault gone for the whole check; the incident is resolved",
  VERIFY_FAILED: (data) => `Verification found the fault still there${Number(data.attempt) > 0 ? ` (attempt ${String(data.attempt)})` : ""}`,
  VERIFY_RETRY: () => "Verification found the fault still there; Diagnosis runs again (attempt 2)",
  VERIFY_GAVE_UP: () => "Verification gave up after two attempts; a person needs to decide",
  FIX_RECORD_DRAFTED: (data) =>
    data.drafted_by === "fallback" ? "A fix record was drafted from the incident's facts, for a person to review" : "A fix record was drafted, for a person to review",
  FIX_RECORD_APPROVED: (data) => `A fix record was approved and goes to the knowledge base${data.reason ? `: ${String(data.reason)}` : ""}`,
  FIX_RECORD_REJECTED: (data) => `A fix record was rejected${data.reason ? `: ${String(data.reason)}` : ""}`,
};

/** "10-minute" or "45-second", for a window's length. */
export function windowLabel(seconds: number): string {
  return seconds >= 60 ? `${Math.round(seconds / 60)}-minute` : `${seconds}-second`;
}

/* ------------------------------------------------------------------------------------------ the code-fix path */
/** What the SDLC service's work item status means, in a few words. */
export const CODE_STATUS_LABELS: Record<CodeWorkStatus, string> = {
  SUBMITTING: "Sending to the SDLC service",
  SUBMIT_FAILED: "Could not be sent",
  RECEIVED: "Received",
  ACCEPTED: "Accepted, waiting for a work slot",
  REJECTED: "Refused at intake",
  PRE_QA: "Pre QA is reproducing the problem",
  ENVIRONMENT_ISSUE: "Environment issue, needs a person",
  NOT_REPRODUCIBLE: "Could not be reproduced",
  NEEDS_INFO: "Needs an answer",
  CODING: "Working on the change",
  PR_OPEN: "Merge request open, checks running",
  DONE: "Ready for review",
  MERGED: "Merged",
  DEPLOYING: "Deploy check running",
  POST_QA: "Post QA is verifying the fix",
  RESOLVED: "Resolved",
  CLOSED: "Closed without merging",
  FAILED: "Failed",
  CANCELLED: "Cancelled",
};

/** Statuses after which nothing more happens to the work item. */
export const CODE_ENDED: readonly CodeWorkStatus[] = ["SUBMIT_FAILED", "REJECTED", "NOT_REPRODUCIBLE", "RESOLVED", "CLOSED", "FAILED", "CANCELLED"];

const INTAKE_REASONS: Record<string, string> = {
  approver_is_requester: "the approver and the requester are the same person",
  repository_not_allowed: "the repository isn't registered and allowed",
  daily_limit_reached: "the daily limit of code fixes is used up",
  open_pr_limit_reached: "the repository already has its limit of open merge requests",
  approval_not_recorded: "Aegis has no matching approval on record",
  approval_unverifiable: "Aegis could not be reached to confirm the approval",
};

const REWORK_CAUSES: Record<string, string> = {
  test_failures: "the tests failed",
  scanner_blockers: "a scanner found blockers",
  review_blockers: "the reviewer found blockers",
  ci_red: "CI failed",
  changes_requested: "a person asked for changes",
};

const FAILED_REASONS: Record<string, string> = {
  rounds_exhausted: "the 3 rounds are used up",
  stage_failed: "a stage failed",
  stage_error: "a stage failed twice",
  cancelled: "it was cancelled",
  no_answer: "a question stayed unanswered",
  ci_timeout: "CI gave no result in time",
};

const text = (v: unknown) => (typeof v === "string" ? v.trim() : "");
const withDetail = (head: string, detail: string) => (detail ? `${head}: ${detail}` : head);

const CODE_EVENT_SENTENCES: Record<string, (data: Record<string, unknown>) => string> = {
  APPROVED: (d) => withDetail("A code fix was approved and sent to the SDLC service", text(d.reason)),
  REJECTED: (d) => withDetail("The code fix was rejected; nothing was sent", text(d.reason)),
  // The service's own refusal at intake carries a reason code and a detail.
  REFUSED: (d) => {
    const code = text(d.reason);
    return `The SDLC service refused the code fix: ${INTAKE_REASONS[code] ?? (text(d.detail) || code.replace(/_/g, " "))}`;
  },
  SUBMITTED: () => "The code fix was delivered to the SDLC service",
  SUBMIT_FAILED: (d) => withDetail(`The code fix could not be sent to the SDLC service${Number(d.attempts) > 0 ? ` after ${String(d.attempts)} tries` : ""}`, text(d.error)),
  CANCEL_REQUESTED: (d) => withDetail("Cancelling the code fix was asked for", text(d.reason)),
  ACCEPTED: () => "The SDLC service accepted the code fix; the SDLC planner starts when a work slot is free",
  QUESTION: (d) =>
    d.reminder === true
      ? `The SDLC service is still waiting for an answer${text(d.question) ? `: ${text(d.question)}` : ""}`
      : `The SDLC service asked a question${text(d.question) ? `: ${text(d.question)}` : ""}`,
  ANSWERED: () => "The question was answered; work goes on",
  NOT_REPRODUCED: (d) => `Pre QA could not reproduce the problem${text(d.reason) ? `: ${text(d.reason)}` : ""}; no code was changed`,
  ENVIRONMENT_ISSUE: (d) => withDetail("Pre QA found an environment problem; a person needs to fix it", text(d.summary)),
  ENVIRONMENT_RESOLVED: (d) => withDetail("A person confirmed the environment problem is fixed", text(d.note)),
  DEPLOYED: () => "The fix was deployed; Post QA verifies it next",
  POST_QA_FAILED: (d) => withDetail("Post QA could not verify the fix on the deployed app; back to coding", text(d.details)),
  RESOLVED: () => "Post QA verified the fix on the deployed app; the 7-day watch starts",
  PR_OPENED: (d) => `A merge request was opened${Number(d.pr_number) > 0 ? ` (#${String(d.pr_number)})` : ""}`,
  READY: () => "The checks passed on the merge request; a person reviews and merges it",
  REWORK: (d) => `Back to coding${Number(d.round) > 0 ? `, round ${String(d.round)}` : ""}: ${REWORK_CAUSES[text(d.cause)] ?? (text(d.cause).replace(/_/g, " ") || "more work is needed")}`,
  CHANGES_REQUESTED: (d) => withDetail("Changes were asked for on the merge request", text(d.text) || text(d.comments)),
  MERGED: (d) => `The merge request was merged${text(d.merged_by) ? ` by ${text(d.merged_by)}` : ""}; the deploy check and Post QA come next`,
  CLOSED: () => `The merge request was closed without merging; back to Decision`,
  FAILED: (d) => {
    const reason = text(d.reason);
    if (reason === "cancelled") return CODE_EVENT_SENTENCES.CANCELLED!(d);
    return withDetail(`The code fix failed${reason ? ` (${FAILED_REASONS[reason] ?? reason.replace(/_/g, " ")})` : ""}`, text(d.detail));
  },
  WATCH_STARTED: () => "Watch started: Oversight checks the deployed fix for 7 days",
  WATCH_CLOSED: (d) => `The 7-day watch ended with no recurrence${Number(d.checks) > 0 ? ` after ${String(d.checks)} checks` : ""}; the incident is closed`,
  WATCH_REOPENED: (d) => withDetail("The error came back during the 7-day watch; a new fix needs approval", text(d.summary) || text(d.evidence)),
  WATCH_FLAGGED: (d) => withDetail("The error came back again during the 7-day watch; a person must look into it", text(d.summary) || text(d.evidence)),
  // A `failed` event whose reason is `cancelled` is a cancel.
  CANCELLED: (d) => withDetail("The code fix was cancelled", text(d.detail) || text(d.reason)),
};

/** The timeline types Aegis records for the code-fix path (CODE_FIX_*), as their key in CODE_EVENT_SENTENCES. */
const CODE_EVENT_KEYS: Record<string, string> = {
  CODE_FIX_APPROVED: "APPROVED",
  CODE_FIX_REJECTED: "REJECTED",
  CODE_FIX_SUBMITTED: "SUBMITTED",
  CODE_FIX_SUBMIT_FAILED: "SUBMIT_FAILED",
  CODE_FIX_ACCEPTED: "ACCEPTED",
  CODE_FIX_REFUSED: "REFUSED",
  CODE_FIX_QUESTION: "QUESTION",
  CODE_FIX_ANSWERED: "ANSWERED",
  CODE_FIX_NOT_REPRODUCED: "NOT_REPRODUCED",
  CODE_FIX_PR_OPENED: "PR_OPENED",
  CODE_FIX_READY: "READY",
  CODE_FIX_REWORK: "REWORK",
  CODE_FIX_CHANGES_REQUESTED: "CHANGES_REQUESTED",
  CODE_FIX_CANCEL_REQUESTED: "CANCEL_REQUESTED",
  CODE_FIX_MERGED: "MERGED",
  CODE_FIX_CLOSED: "CLOSED",
  CODE_FIX_FAILED: "FAILED",
  CODE_FIX_ENVIRONMENT_ISSUE: "ENVIRONMENT_ISSUE",
  CODE_FIX_ENVIRONMENT_RESOLVED: "ENVIRONMENT_RESOLVED",
  CODE_FIX_DEPLOYED: "DEPLOYED",
  CODE_FIX_POST_QA_FAILED: "POST_QA_FAILED",
  CODE_FIX_RESOLVED: "RESOLVED",
  OVERSIGHT_WATCH_STARTED: "WATCH_STARTED",
  OVERSIGHT_WATCH_CLOSED: "WATCH_CLOSED",
  OVERSIGHT_WATCH_REOPENED: "WATCH_REOPENED",
  OVERSIGHT_WATCH_FLAGGED: "WATCH_FLAGGED",
};

/** The sentence key of a timeline type of the code-fix path, or null for any other type. */
export function codeEventKey(type: string): string | null {
  return CODE_EVENT_KEYS[type.toUpperCase()] ?? null;
}

/** True for any timeline entry of the code-fix path (the code-change-needed note included). */
export const isCodeEvent = (type: string) => type.toUpperCase() === "CODE_CHANGE_NEEDED" || codeEventKey(type) !== null;

/* ---------------------------------------------------------------------------------- the model rules of the SDLC agents */
/** What to say when linking a model to an SDLC agent breaks one of the two rules; null for any other failure. */
export function modelRuleMessage(code: string | undefined, agent: string, model: string): string | null {
  if (code === "MODEL_NOT_FIT_FOR_CODING")
    return `${model} isn't marked fit for coding, so it can't be the model of ${agent}. Mark it fit on the AI Models tab (an Admin does that), or choose another model.`;
  if (code === "REVIEWER_SAME_AS_CODER")
    return `${agent} must use a different model from ${AGENT_NAMES.sdlc_coder}, so that a second model checks the Coder's work. Choose another model for it.`;
  return null;
}

/** One line for a timeline entry. */
export function timelineSentence(event: IncidentEvent): string {
  const data = event.data;
  const newEvent = NEW_EVENT_SENTENCES[event.type.toUpperCase() as NewEventType];
  if (newEvent) return newEvent(data);
  const code = codeEventKey(event.type);
  if (code) return CODE_EVENT_SENTENCES[code]!(data);
  switch (event.type) {
    case "DETECTED":
      if (data.component_down) return `${String(data.component_down)} is down: ${String(data.summary ?? "")}`;
      return data.suspected
        ? `Detected, with low confidence (Suspected): ${String(data.summary ?? "")}`
        : `Detected: ${String(data.summary ?? "")}`;
    case "CONFIRMED":
      return `Confirmed as a real fault: ${String(data.reason ?? "")}`;
    case "DETECTION_GROUPED":
      if (data.component_down) return `${String(data.component_down)} still isn't answering; grouped into this incident`;
      return "Detected again on the same entity; grouped into this incident";
    case "DECISION_RECORDED": {
      const outcome = String(data.outcome ?? "");
      const wouldBe = data.would_be as { outcome?: string } | null;
      if (outcome === "HOLD") return HOLD_REASONS[String(data.reason)] ?? "Held";
      if (data.component_down && data.action_code == null) return "No automatic action - a person needs to look";
      if (outcome === "SHADOW" && wouldBe?.outcome === "RUN") {
        return `Would have run ${String(data.action_code ?? "the action")} (Shadow)`;
      }
      if (outcome === "SHADOW" && wouldBe?.outcome === "NEEDS_APPROVAL") {
        return `Would have requested approval for ${String(data.action_code ?? "the action")} (Shadow)`;
      }
      return `Decision: ${outcome.toLowerCase().replace("_", " ")} (check ${String(data.check)})`;
    }
    case "HELD":
      return HOLD_REASONS[String(data.reason)] ?? "Held";
    case "RELEASED":
      return "Released and re-evaluated";
    case "CLOSED":
      if (data.recovered) return String(data.reason ?? "The component answers again");
      return `Closed: ${String(data.reason ?? data.close_reason ?? "")}`;
    case "RESOLUTION_RECORDED":
      return data.review_status === "needs_review"
        ? "Resolution record written; it needs categorising"
        : "Resolution record written";
    case "RESOLUTION_CATEGORISED": {
      const label = CATEGORY_LABELS[data.category as ResolutionCategory] ?? String(data.category);
      return data.previous_category ? `Re-categorised as ${label}` : `Categorised as ${label}`;
    }
    case "APPROVAL_REQUESTED":
      return `Approval requested to run ${String(data.action_code ?? "the action")}${
        data.precondition_ok === false ? " (its precondition doesn't hold right now)" : ""
      }`;
    case "APPROVAL_DECIDED": {
      const approved = data.decision === "approved";
      const instruction = typeof data.instruction === "string" ? data.instruction : "";
      const reason = givenReason(String(data.reason ?? ""), instruction);
      return `${approved ? "Approved" : "Rejected"}${reason || !instruction ? `: ${reason}` : ""}${instruction ? ` · instruction for the Decision agent: ${instruction}` : ""}`;
    }
    case "APPROVAL_ESCALATED":
      return "Nobody has decided yet: the approval needs attention";
    case "APPROVAL_EXPIRED":
      return "The approval expired without a decision";
    case "APPROVAL_CANCELLED":
      return `Approval cancelled: ${String(data.reason ?? "")}`;
    case "ACTION_STARTED":
      return `Calling ${String(data.action_code ?? "the action")} on the product`;
    case "ACTION_SUCCEEDED":
      return `${String(data.action_code ?? "The action")} ran; the product reported success`;
    case "ACTION_FAILED":
      return `${String(data.action_code ?? "The action")} failed: ${refusalSentence(String(data.reason ?? ""))}`;
    case "ACTION_REFUSED":
      return refusalSentence(String(data.reason ?? ""));
    case "RESOLVED":
      return "Resolved: the action was verified";
    case "SOLUTION_PROPOSED":
      return data.source === "agent"
        ? `Diagnosis version ${String(data.version)}${data.thin_evidence ? " (thin evidence)" : ""}`
        : `Diagnosis version ${String(data.version)}: the catalog's workaround${data.note ? ` (${String(data.note)})` : ""}`;
    case "SOLUTION_REJECTED":
      return `A drafted diagnosis failed its checks and isn't shown: ${String(data.reason ?? "")}`;
    case "INCIDENT_ROUTED":
      return `Routed to ${String(data.owner ?? "its owner")}${data.contact ? ` (${String(data.contact)})` : ""}`;
    case "PLAN_REQUESTED":
      return data.caused_by === "asked"
        ? "Another proposal was asked for"
        : `The plan of diagnosis version ${String(data.solution_version ?? "")} was asked for`;
    case "MANUAL_TAKEN":
      return `${String(data.by ?? "Someone")} is doing it by hand: ${String(data.reason ?? "")}`;
    default:
      return String(event.type).toLowerCase().replace(/_/g, " ");
  }
}

export function formatDuration(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m`;
  const hours = Math.floor(minutes / 60);
  if (hours < 48) return `${hours}h ${minutes % 60}m`;
  return `${Math.floor(hours / 24)}d ${hours % 24}h`;
}

/** "operator@aegis.local" becomes "Operator"; "jane.doe@rite.digital" becomes "Jane Doe". */
export function displayName(email: string): string {
  const local = email.split("@")[0] ?? email;
  return local
    .split(/[._-]+/)
    .filter(Boolean)
    .map((part) => part.charAt(0).toUpperCase() + part.slice(1))
    .join(" ");
}

export function initials(email: string): string {
  const name = displayName(email);
  const letters = name.split(" ").map((part) => part.charAt(0));
  return (letters.length > 1 ? `${letters[0] ?? ""}${letters[letters.length - 1] ?? ""}` : name.slice(0, 2)).toUpperCase();
}
