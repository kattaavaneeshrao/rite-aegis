/* Oversight reviews and interval Audit reports (Aegis v2, aegisrite-service B7). Oversight reviews every decision with a
   verdict; people agree or disagree. The Audit agent writes a report on an interval; an Admin can ask for one now. */

import { api, post, qs } from "./client";
import type {
  AuditReport,
  AuditReportDetail,
  HumanVerdict,
  OversightAgent,
  OversightReview,
  OversightSummary,
  OversightVerdict,
} from "./types";

export interface ReviewQuery {
  product?: string;
  verdict?: OversightVerdict;
  agent?: OversightAgent;
  incident_id?: string;
  human?: "agreed" | "disagreed" | "none";
  limit?: number;
  offset?: number;
}

export const fetchOversightReviews = (f: ReviewQuery) =>
  api<OversightReview[]>(`/api/v1/oversight/reviews${qs({ ...f, offset: f.offset || undefined })}`);
export const fetchOversightReview = (id: string) => api<OversightReview>(`/api/v1/oversight/reviews/${id}`);
export const fetchOversightSummary = (product?: string) => api<OversightSummary>(`/api/v1/oversight/summary${qs({ product })}`);

/** Agreeing may carry a note; disagreeing needs one of 3 to 500 characters. */
export async function markReview(id: string, mark: HumanVerdict, note: string) {
  const text = note.trim();
  if (mark === "disagreed" && (text.length < 3 || text.length > 500)) throw new Error("The note needs 3 to 500 characters.");
  if (text.length > 500) throw new Error("The note is at most 500 characters.");
  return post<OversightReview>(`/api/v1/oversight/reviews/${id}:${mark === "agreed" ? "agree" : "disagree"}`, text ? { note: text } : {});
}

export const fetchAuditReports = (limit: number, offset = 0) =>
  api<AuditReport[]>(`/api/v1/audit/reports${qs({ limit, offset: offset || undefined })}`);
export const fetchAuditReport = (id: string) => api<AuditReportDetail>(`/api/v1/audit/reports/${id}`);

/** Admins: start an interval review now. The service answers 409 ALREADY_RUNNING when one is in progress. */
export const runAuditReview = (reason: string) =>
  post<{ started: boolean; workflow_id: string }>("/api/v1/audit/reports:run", { reason: reason.trim() });
