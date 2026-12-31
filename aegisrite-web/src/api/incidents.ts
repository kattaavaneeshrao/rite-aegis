/* Incidents, their solution, approvals and runs (aegisrite-service app/api/v1/incidents.py, approvals.py). Ported
   from the backend repo's console, which is current with these endpoints. */

import { instructionProblem } from "../incidents/wording";
import { ApiError, api, post, qs } from "./client";
import type {
  ActionRun,
  Approval,
  ApprovalDecided,
  AuditBlock,
  ChatMessage,
  Decision,
  FeedbackVerdict,
  Incident,
  IncidentEvent,
  Plan,
  Resolution,
  ResolutionCategory,
  SimilarIncidents,
  Solution,
  SolutionFeedback,
  Verification,
} from "./types";

const base = (id: string) => `/api/v1/incidents/${id}`;

export const fetchIncident = (id: string) => api<Incident>(base(id));
export const fetchTimeline = (id: string) => api<IncidentEvent[]>(`${base(id)}/timeline`);
export const fetchDecisions = (id: string) => api<Decision[]>(`${base(id)}/decisions`);
export const fetchIncidentAudit = (id: string) => api<AuditBlock[]>(`${base(id)}/audit`);
export const fetchIncidentApprovals = (id: string) => api<Approval[]>(`${base(id)}/approvals`);
export const fetchRuns = (id: string) => api<ActionRun[]>(`${base(id)}/actions`);
export const fetchSimilar = (id: string, limit = 3) => api<SimilarIncidents>(`${base(id)}/similar${qs({ limit })}`);
export const fetchFeedback = (id: string) => api<SolutionFeedback[]>(`${base(id)}/solution/feedback`);
export const fetchChat = (id: string) => api<ChatMessage[]>(`${base(id)}/chat`);

/** null until a solution is drafted. */
export async function fetchSolution(id: string): Promise<Solution | null> {
  try {
    return await api<Solution>(`${base(id)}/solution`);
  } catch (err) {
    if (err instanceof ApiError && err.code === "SOLUTION_NOT_READY") return null;
    throw err;
  }
}

/** Every proposal of the Planning agent, oldest first by round then decision order. A round can appear more than once. */
export const fetchPlans = (id: string) => api<Plan[]>(`${base(id)}/plans`);

/** null until Verify has run for the incident (it starts after the product reports success). */
export async function fetchVerification(id: string): Promise<Verification | null> {
  try {
    return await api<Verification>(`${base(id)}/verification`);
  } catch (err) {
    if (err instanceof ApiError && err.code === "VERIFICATION_NOT_FOUND") return null;
    throw err;
  }
}

/** null while the incident is open. */
export async function fetchResolution(id: string): Promise<Resolution | null> {
  try {
    return await api<Resolution>(`${base(id)}/resolution`);
  } catch (err) {
    if (err instanceof ApiError && err.code === "RESOLUTION_NOT_FOUND") return null;
    throw err;
  }
}

export const closeIncident = (id: string, reason: string) => post(`${base(id)}:close`, { reason });
export const confirmIncident = (id: string, reason: string) => post(`${base(id)}:confirm`, reason ? { reason } : {});
export const dismissIncident = (id: string, reason: string) => post(`${base(id)}:dismiss`, { reason });
/** Mute the error patterns a new-error incident was raised from; a Suspected one is also dismissed. */
export const muteIncidentErrors = (id: string, reason: string) =>
  post<{ incident_id: string; patterns: { component: string; template_id: string; template: string }[]; dismissed: boolean }>(
    `${base(id)}:mute-errors`,
    { reason },
  );
export const categorise = (id: string, body: { category: ResolutionCategory; note?: string; reason?: string }) =>
  post<Resolution>(`${base(id)}/resolution:categorise`, body);
export const giveFeedback = (id: string, body: { version: number; verdict: FeedbackVerdict; edited_text?: string; note?: string }) =>
  post<SolutionFeedback>(`${base(id)}/solution/feedback`, body);
export const repropose = (id: string, reason: string) => post(`${base(id)}:repropose`, { reason });
export const proposePlan = (id: string, version: number, reason: string) => post(`${base(id)}/solution:propose`, { version, reason });
export const sendChat = (id: string, text: string) => post<ChatMessage>(`${base(id)}/chat`, { text });
export const doItMyself = (id: string, reason: string) => post(`${base(id)}:do-it-myself`, { reason });
export const doneByHand = (id: string, note: string) => post(`${base(id)}:done`, { reason: note });

/**
 * Approving takes a reason. Rejecting takes a reason, an instruction for Planning (Planning then makes a new plan that
 * follows it), or both: with an instruction the reason is optional.
 */
export async function decide(approvalId: string, approve: boolean, reason: string, instruction?: string) {
  const why = reason.trim();
  const how = approve ? "" : (instruction ?? "").trim();
  if (!approve) {
    if (!why && !how) throw new Error("Give a reason, or an instruction for the Decision agent.");
    const problem = instructionProblem(how);
    if (problem) throw new Error(problem);
  }
  return post<ApprovalDecided>(`/api/v1/approvals/${approvalId}:${approve ? "approve" : "reject"}`, {
    ...(why ? { reason: why } : {}),
    ...(how ? { instruction: how } : {}),
  });
}

/* The rule and action catalogs (app/schemas/catalog.py): imported from a pack file, then edited in the Catalog. */
export interface CatalogAction {
  code: string;
  name: string;
  description: string;
  preview: string;
  endpoint_path: string;
  parameters_schema: Record<string, unknown>;
  precondition: string;
  verification: string;
  rollback: string;
  affected_systems: string[];
  affects: string[];
  enabled: boolean;
  pack_version: string;
}
export interface CatalogRule {
  code: string;
  name: string;
  component: string;
  signature: string;
  default_tier: string;
  default_priority: string;
  grouping_window_seconds: number;
  action_code: string | null;
  action_parameters: Record<string, string> | null;
  action_plan: { code: string; parameters: Record<string, string> }[] | null;
  enabled: boolean;
  /** How the pre-filter recognises it in log lines; none for the platform's U01 and U02. */
  detection: Record<string, unknown> | null;
  pack_version: string;
}
export const fetchActions = (product: string) => api<CatalogAction[]>(`/api/v1/actions${qs({ product })}`);
export const fetchRules = (product: string) => api<CatalogRule[]>(`/api/v1/rules${qs({ product })}`);

export const fetchAuditBlocks = (limit = 20, offset = 0) =>
  api<AuditBlock[]>(`/api/v1/audit/blocks${qs({ limit, offset: offset || undefined })}`);
