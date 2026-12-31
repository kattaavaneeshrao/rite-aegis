/* Changing an application's rules and actions (aegisrite-service app/api/v1/catalog.py, story A-03): import a pack file,
   or add and change them one at a time. Admins, with a recent sign-in and a reason. */

import { api, post, put, qs } from "./client";
import type { CatalogAction, CatalogRule } from "./incidents";
import type { FixRecord, FixRecordStatus } from "./types";

export interface PackImported {
  /** The application the pack was written for; it goes into the one chosen either way. */
  written_for: string;
  product: string;
  version: string;
  changes: string[];
  dry_run: boolean;
  /** Whether its fault documents reached the knowledge base; null on a dry run. */
  knowledge: string | null;
}

export const importPack = (product: string, pack: unknown, reason: string, dryRun: boolean) =>
  post<PackImported>(`/api/v1/products/${product}/pack:import`, { pack, reason, dry_run: dryRun });

export interface RuleBody {
  name: string;
  component: string;
  signature: string;
  default_tier: string;
  default_priority: string;
  action_plan: { code: string; parameters: Record<string, string> }[];
  detection: Record<string, unknown>;
  reason: string;
}

export const saveRule = (product: string, code: string, body: RuleBody) =>
  put<{ rule: CatalogRule; knowledge: string }>(`/api/v1/products/${product}/rules/${code}`, body);

export type ActionBody = Omit<CatalogAction, "code" | "pack_version"> & { reason: string };

export const saveAction = (product: string, code: string, body: ActionBody) =>
  put<CatalogAction>(`/api/v1/products/${product}/actions/${code}`, body);

/** The path the action-endpoint contract gives an action's code (contracts/action-endpoint.v1.yaml). */
export const actionPath = (code: string) => `/aegis/actions/${code}`;

/* An application's log mapping and freshness schedule (story A-04). `body` is null until one is set. */
export interface LogSetting<T> {
  product: string;
  body: T | null;
  revision: number | null;
  updated_by: string | null;
  updated_at: string | null;
}

export interface FieldSource {
  labels?: string[];
  json?: string[];
  regex?: string | null;
}

export interface LogMappingBody {
  fields?: Partial<Record<"level" | "component" | "entity" | "request_id" | "status", FieldSource>>;
  attributes?: Record<string, FieldSource>;
  levels?: Record<string, string>;
  /** HTTP statuses that make a line an error: classes ("5xx", "4xx") or codes ("401"). Unset: ["5xx"]. */
  error_statuses?: string[];
}

export interface FreshnessBody {
  tables: { entity: string; every_minutes: number; grace_minutes: number; event?: string }[];
}

export const fetchLogMapping = (product: string) => api<LogSetting<LogMappingBody>>(`/api/v1/products/${product}/log-mapping`);
export const saveLogMapping = (product: string, body: LogMappingBody, reason: string) =>
  put<LogSetting<LogMappingBody>>(`/api/v1/products/${product}/log-mapping`, { body, reason });
/* A log mapping suggested from an environment's recent Loki lines: read by code, with the AI model asked about what code
   couldn't find when `use_model`. Nothing is saved; an Admin reviews it, puts it in the editor and saves it as usual. */
export type MappingField = "level" | "component" | "entity" | "request_id";

export interface SuggestedField {
  field: MappingField;
  /** Share of the lines the field was filled on, 0 to 1. */
  filled: number;
  sources: string[];
  examples: string[];
  note: string | null;
  by_model: boolean;
}

export interface SuggestedAttribute {
  name: string;
  source: string;
  filled: number;
  examples: string[];
}

export interface SuggestedSample {
  text: string;
  labels: Record<string, string>;
  level: string | null;
  component: string | null;
  entity: string | null;
  request_id: string | null;
  attributes: Record<string, string>;
}

export interface LogMappingSuggestion {
  body: LogMappingBody;
  lines: number;
  /** Lines seen per format, such as json and plain. */
  formats: Record<string, number>;
  /** Always level, component, entity, request_id, in that order. */
  fields: SuggestedField[];
  attributes: SuggestedAttribute[];
  unknown_levels: string[];
  samples: SuggestedSample[];
  /** not_asked, used, no_change, no_model, model_down, invalid_answer, off, paused, or another reason it wasn't asked. */
  model: string;
  notes: string[];
}

/** Can take up to a minute when the model is asked. The client sets no timeout of its own; nginx gives this path 120 s. */
export const suggestLogMapping = (product: string, environment: string, useModel: boolean) =>
  post<LogMappingSuggestion>(`/api/v1/products/${product}/log-mapping:suggest`, { environment, use_model: useModel });

export const fetchFreshness = (product: string) => api<LogSetting<FreshnessBody>>(`/api/v1/products/${product}/freshness`);
export const saveFreshness = (product: string, body: FreshnessBody, reason: string) =>
  put<LogSetting<FreshnessBody>>(`/api/v1/products/${product}/freshness`, { body, reason });

/* An application's knowledge (story A-05): its documents in the knowledge base. */
export interface KnowledgeDocument {
  document_id: string;
  external_ref: string;
  doc_type: string;
  title: string | null;
  status: string;
  chunk_count: number;
  last_error: string | null;
  quarantine_reason: string | null;
  indexed_at: string | null;
  updated_at: string;
}

export const fetchKnowledge = (product: string) => api<KnowledgeDocument[]>(`/api/v1/products/${product}/knowledge/documents`);

export const addKnowledge = (
  product: string,
  body: { filename: string; content_base64: string; content_type: string | null; doc_type: "runbook" | "manual"; title: string | null; reason: string },
) => post<{ document_id: string | null; outcome: string; chunks: number; reason: string | null }>(`/api/v1/products/${product}/knowledge/documents`, body);

export const removeKnowledge = (product: string, documentId: string, reason: string) =>
  post(`/api/v1/products/${product}/knowledge/documents/${documentId}:delete`, { reason });

/** A file's content as base64, for an upload. */
export async function base64Of(file: File): Promise<string> {
  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(binary);
}

/* Fix records (Aegis v2): what worked for an incident, drafted by Verify once the fix held. A person approves one to add it
   to the knowledge base, or rejects it. */
export interface FixRecordQuery {
  product?: string;
  status?: FixRecordStatus;
  limit?: number;
  offset?: number;
}

export const fetchFixRecords = (f: FixRecordQuery) => api<FixRecord[]>(`/api/v1/fix-records${qs({ ...f, offset: f.offset || undefined })}`);
export const fetchFixRecord = (id: string) => api<FixRecord>(`/api/v1/fix-records/${id}`);

/** Approving or rejecting takes a reason of 3 to 500 characters. */
export async function decideFixRecord(id: string, approve: boolean, reason: string) {
  const why = reason.trim();
  if (why.length < 3 || why.length > 500) throw new Error("The reason needs 3 to 500 characters.");
  return post<FixRecord>(`/api/v1/fix-records/${id}:${approve ? "approve" : "reject"}`, { reason: why });
}

/* Suggested faults: known faults Aegis drafted from unknown faults that were fixed (a fix record approved, or a code fix's
   7-day watch closed clean). An Admin approves one, which opens the rule form filled in, or rejects it. */
export type FaultSuggestionStatus = "pending" | "approved" | "rejected" | "adopted";

/** The rule's values as the rule form takes them. */
export interface FaultDraft {
  name: string;
  component: string;
  signature: string;
  default_tier: string;
  default_priority: string;
  action_plan: { code: string; parameters: Record<string, string> }[];
  detection: Record<string, unknown>;
}

export interface FaultSuggestion {
  id: string;
  incident_id: string;
  incident_ref: string;
  product: string;
  environment: string;
  /** fix_record: an action fixed it; watch: a code fix held for 7 days. */
  source: "fix_record" | "watch";
  code: string;
  draft: FaultDraft;
  cause: string;
  resolution: string;
  sample_lines: string[];
  drafted_at: string;
  status: FaultSuggestionStatus;
  decided_by: string | null;
  decided_at: string | null;
  decision_reason: string | null;
  rule_code: string | null;
  adopted_at: string | null;
}

export const fetchFaultSuggestions = (product: string, status?: FaultSuggestionStatus) =>
  api<FaultSuggestion[]>(`/api/v1/fault-suggestions${qs({ product, status })}`);

/** Approving or rejecting takes a reason of 3 to 500 characters. */
export async function decideFaultSuggestion(id: string, approve: boolean, reason: string) {
  const why = reason.trim();
  if (why.length < 3 || why.length > 500) throw new Error("The reason needs 3 to 500 characters.");
  return post<FaultSuggestion>(`/api/v1/fault-suggestions/${id}:${approve ? "approve" : "reject"}`, { reason: why });
}

/** Record the rule an approved suggestion was saved as. */
export const markFaultSuggestionAdopted = (id: string, ruleCode: string) =>
  post<FaultSuggestion>(`/api/v1/fault-suggestions/${id}:adopted`, { rule_code: ruleCode });
