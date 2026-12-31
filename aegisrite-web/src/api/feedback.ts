/* Thumbs up or down on what the agents produced, and the per-agent Accuracy view (aegisrite-service
   app/api/v1/ai_feedback.py). */

import { api, post } from "./client";

export type ThumbSubject = "diagnosis" | "fix" | "code_review";
export type Thumb = "up" | "down";

export interface AiFeedback {
  id: string;
  incident_id: string;
  subject: ThumbSubject;
  agent_key: string;
  ref: string | null;
  verdict: Thumb;
  reason: string | null;
  given_by: string;
  given_at: string;
}

export interface AccuracyWindow {
  up: number;
  down: number;
  /** 0 to 100; null when nobody voted in the window. */
  percent_up: number | null;
}

export interface AgentAccuracy {
  agent_key: string;
  name: string;
  days_30: AccuracyWindow;
  days_90: AccuracyWindow;
  latest_down: { reason: string; given_by: string; given_at: string; incident_id: string; subject: ThumbSubject }[];
}

export const fetchAiFeedback = (id: string) => api<AiFeedback[]>(`/api/v1/incidents/${id}/ai-feedback`);
export const giveThumb = (id: string, body: { subject: ThumbSubject; verdict: Thumb; reason?: string; ref?: string }) =>
  post<AiFeedback>(`/api/v1/incidents/${id}/ai-feedback`, body);
export const fetchAccuracy = () => api<AgentAccuracy[]>("/api/v1/feedback/accuracy");
