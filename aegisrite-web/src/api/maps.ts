/* Each environment's System Map (aegisrite-service app/api/v1/maps.py, app/schemas/system_map.py). */

import { api, del, post, put } from "./client";
import type { Readiness } from "./types";

export interface FieldSpec {
  key: string;
  label: string;
  kind: "text" | "url" | "secret" | "select" | "number" | "toggle" | "list";
  required: boolean;
  default: string | null;
  options: string[];
  placeholder: string | null;
  /** Shown, and checked, only when another field has this value. */
  when: [string, string] | null;
  max_length: number;
  minimum: number | null;
}

export interface ComponentType {
  key: string;
  name: string;
  group: "needed" | "integration" | "monitored" | null;
  shape: "hub" | "system" | "external";
  description: string;
  fields: FieldSpec[];
  need: "log" | "actions" | "notify" | null;
  testable: boolean;
  connect: string[];
  singleton: boolean;
}

export interface Component {
  id: string;
  type: string;
  name: string;
  x: number;
  y: number;
  values: Record<string, unknown>;
}

export interface Secret {
  set: boolean;
  hint: string;
  pending: boolean;
}

export interface Link {
  id: string;
  a: string;
  b: string;
  label: string;
}

export type LiveStatus = "connected" | "degraded" | "down" | "not_monitored";

export interface LiveComponent extends Component {
  secrets: Record<string, Secret>;
  status: LiveStatus;
  reasons: string[];
  incident_ids: string[];
}

export interface MapRead {
  product: string;
  environment: string;
  version: number | null;
  saved_by: string | null;
  saved_at: string | null;
  reason: string | null;
  components: LiveComponent[];
  links: (Link & { status: LiveStatus })[];
  readiness: Readiness[];
  unmapped_log_components: string[];
  draft: { updated_by: string; updated_at: string } | null;
}

export interface TestRead {
  ok: boolean;
  detail: string;
  latency_ms: number;
  at: string;
  /** False once the component changed after the test: it has to be run again. */
  counts: boolean;
}

export interface DraftComponent extends Component {
  secrets: Record<string, Secret>;
  check: { changed: boolean; missing: string[]; addresses: string[]; test_needed: boolean; blockers: string[] };
  test: TestRead | null;
}

export interface DraftRead {
  product: string;
  environment: string;
  base_version: number;
  revision: number;
  updated_by: string;
  updated_at: string;
  components: DraftComponent[];
  links: Link[];
  blockers: string[];
  changes: string[];
  readiness: Readiness[];
  /** Someone saved the map since this draft began: it can't be saved any more. */
  stale: boolean;
}

export interface MapDocument {
  components: Component[];
  links: Link[];
}

const base = (p: string, e: string) => `/api/v1/maps/${p}/${e}`;

export const fetchTypes = () => api<{ types: ComponentType[]; needs: { need: string; label: string; without: string }[] }>("/api/v1/maps/types");
export const fetchMap = (p: string, e: string) => api<MapRead>(base(p, e));
export const fetchDraft = (p: string, e: string) => api<DraftRead>(`${base(p, e)}/draft`);
export const startDraft = (p: string, e: string) => post<DraftRead>(`${base(p, e)}/draft`, {});
export const writeDraft = (p: string, e: string, revision: number, document: MapDocument) =>
  put<DraftRead>(`${base(p, e)}/draft`, { revision, document });
export const setSecret = (p: string, e: string, component: string, field: string, value: string) =>
  put<DraftRead>(`${base(p, e)}/draft/components/${component}/secrets/${field}`, { value });
export const clearSecret = (p: string, e: string, component: string, field: string) =>
  del<DraftRead>(`${base(p, e)}/draft/components/${component}/secrets/${field}`);
export const testComponent = (p: string, e: string, component: string) =>
  post<{ test: TestRead; draft: DraftRead }>(`${base(p, e)}/draft/components/${component}:test`);
export const saveDraft = (p: string, e: string, reason: string) => post<MapRead>(`${base(p, e)}/draft:save`, { reason });
export const discardDraft = (p: string, e: string) => del<MapRead>(`${base(p, e)}/draft`);

/** The document a draft holds, without what the server adds to it. */
export const documentOf = (d: { components: Component[]; links: Link[] }): MapDocument => ({
  components: d.components.map(({ id, type, name, x, y, values }) => ({ id, type, name, x, y, values })),
  links: d.links.map(({ id, a, b, label }) => ({ id, a, b, label })),
});

export const newId = (prefix: "c" | "l") => `${prefix}-${crypto.randomUUID().slice(0, 8)}`;
