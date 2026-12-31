/* The signed-in person's inbox: everything waiting on them (aegisrite-service GET /api/v1/me/inbox). */

import { useQuery } from "@tanstack/react-query";
import { api, post } from "./client";

export type InboxKind =
  | "approval"
  | "code_fix_approval"
  | "question"
  | "environment_issue"
  | "pr_review"
  | "came_back"
  | "assigned";

/** The order the page groups them in, and how each group is named. */
export const INBOX_GROUPS: { kind: InboxKind; title: string; hint: string }[] = [
  { kind: "approval", title: "Actions to approve", hint: "Runbook actions waiting for a second person" },
  { kind: "code_fix_approval", title: "Code fixes to approve", hint: "A code change Planning proposed" },
  { kind: "question", title: "Questions from the coding agent", hint: "The agent is paused until you answer" },
  { kind: "environment_issue", title: "Environment issues to confirm", hint: "Fix the environment, then confirm it" },
  { kind: "pr_review", title: "Pull requests ready for review", hint: "Opens GitHub" },
  { kind: "came_back", title: "Came back after the fix", hint: "The error returned during the 7-day watch" },
  { kind: "assigned", title: "Assigned to you", hint: "Open incidents routed to you" },
];

export interface InboxAction {
  label: string;
  type: "navigate" | "external" | "api";
  target: string;
  method?: "GET" | "POST" | null;
  body?: Record<string, string> | null;
  confirm?: string | null;
}

export interface InboxItem {
  id: string;
  kind: InboxKind;
  incident_id: string;
  incident_key: string;
  incident_title: string;
  product: string;
  environment: string;
  priority: string;
  since: string;
  age_seconds: number;
  detail: string;
  action: InboxAction;
}

export interface Inbox {
  total: number;
  counts: Record<string, number>;
  items: InboxItem[];
}

export const INBOX_KEY = ["inbox"] as const;
export const INBOX_REFRESH_MS = 30_000;

export const fetchInbox = () => api<Inbox>("/api/v1/me/inbox");

/** The inbox, refreshed every 30 seconds; the rail's badge and the home page read the same query. */
export const useInbox = () => useQuery({ queryKey: INBOX_KEY, queryFn: fetchInbox, refetchInterval: INBOX_REFRESH_MS });

/** Do an `api` action the person confirmed. */
export const runInboxAction = (action: InboxAction) => post<unknown>(action.target, action.body ?? {});
