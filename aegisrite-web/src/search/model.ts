/* The Ctrl+K command bar's data: search results from GET /api/v1/search (aegisrite-service app/api/v1/search.py),
   the commands, and the recent items kept in this browser. Pure functions, so the bar's component stays small. */

import { api } from "../api/client";
import type { Product } from "../api/types";

export type HitKind = "incident" | "pull_request" | "application" | "environment" | "person" | "component";

export interface SearchHit {
  kind: HitKind;
  id: string;
  title: string;
  subtitle: string;
  product: string | null;
  environment: string | null;
  component_id: string | null;
  incident_id: string | null;
  score: number;
}

export const fetchSearch = (q: string, limit = 20) =>
  api<SearchHit[]>(`/api/v1/search?q=${encodeURIComponent(q)}&limit=${limit}`);

/** One row of the bar: where it goes, and the application and environment to switch to first. */
export interface BarItem {
  key: string;
  group: string;
  label: string;
  hint?: string;
  to: string;
  scope?: { product: string; env?: string };
}

export const GROUPS: Record<HitKind, string> = {
  incident: "Incidents",
  pull_request: "Pull requests",
  application: "Applications",
  environment: "Environments",
  component: "System Map",
  person: "People",
};

export function itemOfHit(h: SearchHit): BarItem {
  const base = { key: `${h.kind}:${h.id}`, group: GROUPS[h.kind], label: h.title, hint: h.subtitle };
  switch (h.kind) {
    case "incident":
      return { ...base, to: `/incident/${h.id}` };
    case "pull_request":
      return { ...base, to: `/incident/${h.incident_id ?? ""}` };
    case "application":
      return { ...base, to: "/dashboard", scope: h.product ? { product: h.product } : undefined };
    case "environment":
      return { ...base, to: "/dashboard", scope: h.product && h.environment ? { product: h.product, env: h.environment } : undefined };
    case "component":
      return {
        ...base,
        to: `/map?component=${encodeURIComponent(h.component_id ?? h.id)}`,
        scope: h.product && h.environment ? { product: h.product, env: h.environment } : undefined,
      };
    case "person":
      return { ...base, to: `/people?q=${encodeURIComponent(h.id)}` };
  }
}

// --- commands -----------------------------------------------------------------------------------------------------

const GO_TO: { label: string; to: string; words: string }[] = [
  { label: "Go to Inbox", to: "/action/approvals", words: "inbox approvals waiting" },
  { label: "Go to Incidents", to: "/action/incidents", words: "incidents" },
  { label: "Go to System Health", to: "/health", words: "system health" },
  { label: "Go to System Map", to: "/map", words: "system map" },
  { label: "Go to Settings", to: "/display", words: "settings display preferences" },
];

export interface CommandContext {
  products: Product[];
  /** The incident on screen, and whether it has an approval waiting. */
  incidentId?: string;
  pendingApproval?: boolean;
  canApprove?: boolean;
}

const norm = (s: string) => s.toLowerCase().replace(/\s+/g, " ").trim();

/** "open system map for <app> <env>": every application and environment the words name (or all of them). */
function mapCommands(query: string, products: Product[]): BarItem[] {
  const q = norm(query);
  const m = /^(?:open |go to |show )?(?:the )?system map(?: for)?\s*(.*)$/.exec(q);
  if (!m) return [];
  const rest = (m[1] ?? "").split(" ").filter(Boolean);
  const out: BarItem[] = [];
  for (const p of products) {
    for (const e of p.environments) {
      const hay = norm(`${p.key} ${p.name} ${e.key}`).replace(/[_-]/g, " ");
      if (rest.every((w) => hay.includes(w.replace(/[_-]/g, " ")))) {
        out.push({
          key: `map:${p.key}/${e.key}`,
          group: "Commands",
          label: `Open System Map for ${p.name} ${e.key}`,
          to: "/map",
          scope: { product: p.key, env: e.key },
        });
      }
    }
  }
  return out.slice(0, 6);
}

/** The commands that fit what was typed; with nothing typed, the plain navigation ones (and Approve where it applies). */
export function commandsFor(query: string, ctx: CommandContext): BarItem[] {
  const q = norm(query);
  const out: BarItem[] = [];
  if (ctx.incidentId && ctx.pendingApproval && ctx.canApprove && (!q || "approve".startsWith(q) || q.startsWith("approve"))) {
    out.push({
      key: "approve",
      group: "Commands",
      label: "Approve",
      hint: "Opens this incident at its approval",
      to: `/incident/${ctx.incidentId}`,
    });
  }
  out.push(...mapCommands(q, ctx.products));
  for (const c of GO_TO) {
    if (!q || norm(c.label).includes(q) || c.words.includes(q)) {
      out.push({ key: `go:${c.to}`, group: "Commands", label: c.label, to: c.to });
    }
  }
  return out;
}

// --- recent items -------------------------------------------------------------------------------------------------

const RECENT_KEY = "aegis.search.recent";
const RECENT_MAX = 6;

export function loadRecent(): BarItem[] {
  try {
    const raw = JSON.parse(window.localStorage.getItem(RECENT_KEY) ?? "[]") as BarItem[];
    return Array.isArray(raw) ? raw.filter((r) => r && typeof r.key === "string" && typeof r.to === "string").slice(0, RECENT_MAX) : [];
  } catch {
    return [];
  }
}

export function rememberItem(item: BarItem): void {
  try {
    const next = [{ ...item, group: "Recent" }, ...loadRecent().filter((r) => r.key !== item.key)].slice(0, RECENT_MAX);
    window.localStorage.setItem(RECENT_KEY, JSON.stringify(next));
  } catch {
    // remembered only for this page's life
  }
}
