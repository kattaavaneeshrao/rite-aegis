/* Acting from a Teams card or an email (aegisrite-service app/api/v1/act.py): a button there opens #/act/<token>, a
   short-lived, single-use signed link. Resolving shows what confirming would do and changes nothing; confirming runs
   the console's own action as the signed-in person (the backend checks their role, recent sign-in and, for approvals,
   that they did not cause the proposal). The token goes in the body, never the address. */

import { post } from "./client";

export type ActAction = "approval.approve" | "approval.reject" | "codefix.approve" | "codefix.reject" | "env.resolved" | "question.answer";

export interface ActLink {
  action: ActAction;
  verb: string;
  tone: "primary" | "danger";
  channel: "teams" | "email";
  incident: { id: string; key: string; title: string; product: string; environment: string; priority: string };
  /** What the person is asked about: the plan's steps, the code change, the environment problem, the question. */
  lines: string[];
  input: { name: "reason" | "text" | "note"; label: string; required: boolean };
  /** For an answer: the question the page shows, so the answer cannot land on a newer one. */
  question_id: string | null;
  expires_at: string;
}

export interface ActDone {
  action: ActAction;
  incident_id: string;
  message: string;
  settled: boolean;
}

export const resolveActLink = (token: string) => post<ActLink>("/api/v1/act-links:resolve", { token });

export const confirmActLink = (token: string, link: ActLink, value: string) =>
  post<ActDone>("/api/v1/act-links:confirm", {
    token,
    [link.input.name]: value.trim(),
    ...(link.question_id ? { question_id: link.question_id } : {}),
  });

/** What the person typed is checked here as the backend will (3 to 500 characters for a reason). */
export function inputProblem(link: ActLink, value: string): string | null {
  const n = value.trim().length;
  if (link.input.name === "reason") return n >= 3 && n <= 500 ? null : "Give a reason of 3 to 500 characters.";
  if (link.input.name === "text") return n >= 1 && n <= 8000 ? null : "The answer needs 1 to 8000 characters.";
  return n <= 2000 ? null : "The note can be up to 2000 characters.";
}

/** The heading for a link that cannot be used, by the backend's code. */
export const UNUSABLE: Record<string, string> = {
  ACT_LINK_INVALID: "This link isn't valid",
  ACT_LINK_EXPIRED: "This link has expired",
  ACT_LINK_USED: "This link was already used",
  ACT_NOT_WAITING: "There is nothing left to do here",
  SELF_APPROVAL: "Someone else must decide this",
  INSUFFICIENT_PERMISSIONS: "Your role can't do this",
  INCIDENT_NOT_FOUND: "This incident no longer exists",
  ACT_LINK_UNAVAILABLE: "Action links aren't available right now",
};
