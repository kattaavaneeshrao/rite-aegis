/* The code-fix path of an incident (Aegis's endpoints in front of the SDLC service): approving the code fix, reading the
   work (status, diff, tests, findings, step log) and the actions on it. The steps, questions, diff and findings are the
   SDLC service's own shapes (contracts/sdlc-service.v1.yaml); the diff and findings are read leniently into the
   console's shapes, because the service passes them through as they are. */

import { parseUnifiedDiff } from "../incidents/diff";
import { ApiError, api, apiMaybe, post } from "./client";
import type { CodeDiff, CodeDiffFile, CodeFinding, CodeFindings, CodeFindingSeverity, CodeQuestion, CodeStep, CodeStepSource, CodeWork } from "./types";

const base = (id: string) => `/api/v1/incidents/${id}`;

/** null until a code fix was approved and sent (the service answers 404 CODE_FIX_NOT_FOUND). */
export async function fetchCodeWork(id: string): Promise<CodeWork | null> {
  try {
    return await api<CodeWork>(`${base(id)}/code`);
  } catch (err) {
    if (err instanceof ApiError && err.code === "CODE_FIX_NOT_FOUND") return null;
    throw err;
  }
}

/** The work's steps. Without `source`: the progress lines the service pushed as `step` events (stored by Aegis), or the
    service's own log when there are none. `service` always asks for the full, hash-chained log. */
export const fetchCodeSteps = (id: string, source?: CodeStepSource) =>
  api<CodeStep[]>(`${base(id)}/code/steps${source ? `?source=${source}` : ""}`);
export const fetchCodeQuestions = (id: string) => api<CodeQuestion[]>(`${base(id)}/code/questions`);

export async function fetchCodeDiff(id: string): Promise<CodeDiff> {
  return normaliseDiff(await apiMaybe<unknown>(`${base(id)}/code/diff`));
}

export async function fetchCodeFindings(id: string): Promise<CodeFindings> {
  return normaliseFindings(await apiMaybe<unknown>(`${base(id)}/code/findings`));
}

/** Approving and rejecting need a reason (the dialog asks for 3 to 500 characters). The incident must be AWAITING_CODE_FIX. */
export const approveCodeFix = (id: string, reason: string) => post(`${base(id)}/code-fix:approve`, { reason });
export const rejectCodeFix = (id: string, reason: string) => post(`${base(id)}/code-fix:reject`, { reason });

/** "Ask for a code fix anyway": moves a Logged only incident onto the code-fix approval path (someone else then approves it). */
export const requestCodeFix = (id: string, reason: string) => post(`${base(id)}/code-fix:request`, { reason });

/** An approver confirms the environment problem Pre QA found is fixed (409 NOT_ENVIRONMENT_ISSUE when it is not waiting on one). */
export const NOTE_MAX = 2000;
export const confirmEnvironmentResolved = (id: string, note: string) => post(`${base(id)}/sdlc/environment-resolved`, { note: note.trim() });

/** The SDLC service takes an answer of 1 to 8000 characters and a change request of 1 to 4000. */
export const ANSWER_MAX = 8000;
export const CHANGES_MAX = 4000;

export function answerProblem(text: string): string | null {
  const n = text.trim().length;
  return n >= 1 && n <= ANSWER_MAX ? null : `The answer needs 1 to ${ANSWER_MAX} characters.`;
}

export function changesProblem(text: string): string | null {
  const n = text.trim().length;
  return n >= 1 && n <= CHANGES_MAX ? null : `Say what to change, in 1 to ${CHANGES_MAX} characters.`;
}

export async function answerCodeQuestion(id: string, questionId: string, text: string) {
  const problem = answerProblem(text);
  if (problem) throw new Error(problem);
  return post(`${base(id)}/code/answers`, { question_id: questionId, text: text.trim() });
}
export const cancelCode = (id: string, reason: string) => post(`${base(id)}/code:cancel`, { reason });
export async function requestCodeChanges(id: string, text: string) {
  const problem = changesProblem(text);
  if (problem) throw new Error(problem);
  return post(`${base(id)}/code:request-changes`, { text: text.trim() });
}

/* ------------------------------------------------------------------------------------- lenient readers */
const isRecord = (v: unknown): v is Record<string, unknown> => typeof v === "object" && v !== null && !Array.isArray(v);
const str = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** A diff as the service sends it: unified text, or files with their patches. Anything else is an empty diff. */
export function normaliseDiff(raw: unknown): CodeDiff {
  const truncated = isRecord(raw) && raw.truncated === true;
  if (typeof raw === "string") return { files: parseUnifiedDiff(raw), truncated };
  if (!isRecord(raw)) return { files: [], truncated };
  if (Array.isArray(raw.files) && raw.files.length) {
    const files: CodeDiffFile[] = [];
    for (const f of raw.files) {
      if (typeof f === "string") {
        files.push({ path: f, status: null, additions: 0, deletions: 0, patch: "" });
        continue;
      }
      if (!isRecord(f)) continue;
      const path = str(f.path) ?? str(f.filename) ?? str(f.name);
      if (!path) continue;
      const patch = str(f.patch) ?? str(f.diff) ?? "";
      const counted = parseUnifiedDiff(patch.includes("@@") ? `diff --git a/${path} b/${path}\n${patch}` : "")[0];
      files.push({
        path,
        status: str(f.status),
        additions: num(f.additions) ?? counted?.additions ?? 0,
        deletions: num(f.deletions) ?? counted?.deletions ?? 0,
        patch,
      });
    }
    return { files, truncated };
  }
  const text = str(raw.diff) ?? str(raw.patch) ?? str(raw.unified);
  return { files: text ? parseUnifiedDiff(text) : [], truncated };
}

const SEVERITIES: CodeFindingSeverity[] = ["blocker", "major", "minor", "info"];

function finding(v: unknown): CodeFinding | null {
  if (!isRecord(v)) return typeof v === "string" && v ? { source: "review", severity: "info", path: null, line: null, message: v } : null;
  const message = str(v.message) ?? str(v.detail) ?? str(v.title);
  if (!message) return null;
  const severity = SEVERITIES.includes(v.severity as CodeFindingSeverity) ? (v.severity as CodeFindingSeverity) : "info";
  return { source: str(v.source) ?? "review", severity, path: str(v.path), line: num(v.line), message };
}

/** Findings as a list, or inside an object that may also name the tests that were added. */
export function normaliseFindings(raw: unknown): CodeFindings {
  const list = Array.isArray(raw) ? raw : isRecord(raw) && Array.isArray(raw.findings) ? raw.findings : [];
  const obj = isRecord(raw) ? raw : {};
  const tests = isRecord(obj.tests) ? obj.tests : {};
  const files = Array.isArray(obj.test_files) ? obj.test_files : Array.isArray(tests.files) ? tests.files : [];
  return {
    findings: list.map(finding).filter((f): f is CodeFinding => f !== null),
    test_files: files.filter((f): f is string => typeof f === "string"),
    test_summary: str(obj.test_summary) ?? str(tests.summary) ?? (typeof obj.summary === "string" ? obj.summary : null),
  };
}
