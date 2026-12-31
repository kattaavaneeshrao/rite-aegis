import { afterEach, describe, expect, it, vi } from "vitest";
import {
  answerCodeQuestion,
  approveCodeFix,
  cancelCode,
  fetchCodeDiff,
  fetchCodeFindings,
  fetchCodeQuestions,
  fetchCodeSteps,
  fetchCodeWork,
  normaliseDiff,
  normaliseFindings,
  rejectCodeFix,
  requestCodeChanges,
} from "./sdlc";

function answer(status: number, body: unknown) {
  const fetchMock = vi.fn().mockResolvedValue({ ok: status < 400, status, json: () => Promise.resolve(body) });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}
const sent = (m: ReturnType<typeof vi.fn>) => JSON.parse((m.mock.calls[0]![1] as RequestInit).body as string);
const path = (m: ReturnType<typeof vi.fn>) => m.mock.calls[0]![0] as string;

afterEach(() => vi.unstubAllGlobals());

describe("reading the code fix", () => {
  it("reads the work, and nothing for an incident whose code fix was never sent (404 CODE_FIX_NOT_FOUND)", async () => {
    const work = { work_item_id: "wi1", status: "CODING", round: 1, max_rounds: 3, not_reproduced: false, mr_url: null, incident_id: "i1", not_reproduced_reason: null, approval: { approval_id: "ap1", approver: "a@x", requester: "r@x", reason: "ok", approved_at: "x" }, repository: "rite/x", base_branch: "main", open_question: null, end_reason: null, end_detail: null, summary: null, attempts: 1, last_error: null, next_attempt_at: null, work_item_count: 1, created_at: "x", updated_at: "x" };
    const ok = answer(200, { success: true, data: work });
    expect(await fetchCodeWork("inc1")).toEqual(work);
    expect(path(ok)).toBe("/api/v1/incidents/inc1/code");
    answer(404, { success: false, data: null, error: { code: "CODE_FIX_NOT_FOUND", message: "No code fix was sent." } });
    expect(await fetchCodeWork("inc1")).toBeNull();
  });

  it("throws every other failure", async () => {
    answer(500, { success: false, data: null, error: { code: "INTERNAL", message: "Boom" } });
    await expect(fetchCodeWork("inc1")).rejects.toThrow("Boom");
    answer(404, { success: false, data: null, error: { code: "INCIDENT_NOT_FOUND", message: "No such incident" } });
    await expect(fetchCodeWork("inc1")).rejects.toThrow("No such incident");
  });

  it("reads the steps and the questions from their own paths", async () => {
    const steps = answer(200, { success: true, data: [{ id: 1 }] });
    expect(await fetchCodeSteps("inc1")).toEqual([{ id: 1 }]);
    expect(path(steps)).toBe("/api/v1/incidents/inc1/code/steps");
    const full = answer(200, { success: true, data: [] });
    await fetchCodeSteps("inc1", "service");
    expect(path(full)).toBe("/api/v1/incidents/inc1/code/steps?source=service");
    const questions = answer(200, { success: true, data: [] });
    await fetchCodeQuestions("inc1");
    expect(path(questions)).toBe("/api/v1/incidents/inc1/code/questions");
  });

  it("reads the diff and the findings, and takes nothing yet as empty", async () => {
    const diff = answer(200, { success: true, data: null });
    expect(await fetchCodeDiff("inc1")).toEqual({ files: [], truncated: false });
    expect(path(diff)).toBe("/api/v1/incidents/inc1/code/diff");
    const findings = answer(200, { success: true, data: null });
    expect(await fetchCodeFindings("inc1")).toEqual({ findings: [], test_files: [], test_summary: null });
    expect(path(findings)).toBe("/api/v1/incidents/inc1/code/findings");
  });
});

describe("acting on the code fix", () => {
  it("approves and rejects with the reason, on the :approve and :reject paths", async () => {
    const approve = answer(200, { success: true, data: {} });
    await approveCodeFix("inc1", "Right fix");
    expect(path(approve)).toBe("/api/v1/incidents/inc1/code-fix:approve");
    expect((approve.mock.calls[0]![1] as RequestInit).method).toBe("POST");
    expect(sent(approve)).toEqual({ reason: "Right fix" });
    const reject = answer(200, { success: true, data: {} });
    await rejectCodeFix("inc1", "Not code");
    expect(path(reject)).toBe("/api/v1/incidents/inc1/code-fix:reject");
    expect(sent(reject)).toEqual({ reason: "Not code" });
  });

  it("sends an answer with the question's id, trimmed", async () => {
    const m = answer(200, { success: true, data: {} });
    await answerCodeQuestion("inc1", "q1", "  PostgreSQL  ");
    expect(path(m)).toBe("/api/v1/incidents/inc1/code/answers");
    expect(sent(m)).toEqual({ question_id: "q1", text: "PostgreSQL" });
  });

  it("does not call the service for an empty or too long answer", async () => {
    const m = answer(200, { success: true, data: {} });
    await expect(answerCodeQuestion("inc1", "q1", "   ")).rejects.toThrow("1 to 8000");
    await expect(answerCodeQuestion("inc1", "q1", "x".repeat(8001))).rejects.toThrow("1 to 8000");
    expect(m).not.toHaveBeenCalled();
  });

  it("cancels with the reason", async () => {
    const m = answer(200, { success: true, data: {} });
    await cancelCode("inc1", "Wrong approach");
    expect(path(m)).toBe("/api/v1/incidents/inc1/code:cancel");
    expect(sent(m)).toEqual({ reason: "Wrong approach" });
  });

  it("asks for changes with the text, and not with an empty or too long one", async () => {
    const m = answer(200, { success: true, data: {} });
    await requestCodeChanges("inc1", " Handle an empty basket ");
    expect(path(m)).toBe("/api/v1/incidents/inc1/code:request-changes");
    expect(sent(m)).toEqual({ text: "Handle an empty basket" });
    const none = answer(200, { success: true, data: {} });
    await expect(requestCodeChanges("inc1", " ")).rejects.toThrow("1 to 4000");
    await expect(requestCodeChanges("inc1", "x".repeat(4001))).rejects.toThrow("1 to 4000");
    expect(none).not.toHaveBeenCalled();
  });

  it("passes a 409 on with its code, for the page to show", async () => {
    answer(409, { success: false, data: null, error: { code: "ALREADY_DECIDED", message: "Decided", details: { decided_by: "carol@example.com" } } });
    await expect(approveCodeFix("inc1", "ok")).rejects.toMatchObject({ code: "ALREADY_DECIDED", status: 409, details: { decided_by: "carol@example.com" } });
  });
});

describe("reading a diff as the service sends it", () => {
  const UNIFIED = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n";

  it("takes unified text, plain or in an object", () => {
    expect(normaliseDiff(UNIFIED).files).toHaveLength(1);
    expect(normaliseDiff({ diff: UNIFIED }).files[0]).toMatchObject({ path: "a.py", additions: 1, deletions: 1 });
    expect(normaliseDiff({ patch: UNIFIED, truncated: true })).toMatchObject({ truncated: true });
  });

  it("takes files with a patch each, using their counts or counting the patch", () => {
    const hunks = "@@ -1 +1,2 @@\n-x\n+y\n+z\n";
    const d = normaliseDiff({
      files: [
        { path: "a.py", status: "modified", additions: 9, deletions: 8, patch: hunks },
        { filename: "b.py", patch: hunks },
        { name: "c.py", diff: "" },
        { nope: 1 },
        "d.py",
      ],
    });
    expect(d.files.map((f) => [f.path, f.status, f.additions, f.deletions])).toEqual([
      ["a.py", "modified", 9, 8],
      ["b.py", null, 2, 1],
      ["c.py", null, 0, 0],
      ["d.py", null, 0, 0],
    ]);
  });

  it("takes anything else as no changes", () => {
    expect(normaliseDiff(null)).toEqual({ files: [], truncated: false });
    expect(normaliseDiff(42)).toEqual({ files: [], truncated: false });
    expect(normaliseDiff({})).toEqual({ files: [], truncated: false });
  });
});

describe("reading findings as the service sends them", () => {
  it("takes a list of findings", () => {
    const f = normaliseFindings([
      { source: "semgrep", severity: "blocker", path: "a.py", line: 3, message: "Secret" },
      { severity: "odd", message: "Unknown severity is information" },
      { source: "x" },
      "A plain string",
    ]);
    expect(f.findings).toEqual([
      { source: "semgrep", severity: "blocker", path: "a.py", line: 3, message: "Secret" },
      { source: "review", severity: "info", path: null, line: null, message: "Unknown severity is information" },
      { source: "review", severity: "info", path: null, line: null, message: "A plain string" },
    ]);
    expect(f.test_files).toEqual([]);
  });

  it("takes an object with the tests that were added and a summary", () => {
    expect(normaliseFindings({ findings: [], test_files: ["t.py", 3], test_summary: "5 passed" })).toEqual({ findings: [], test_files: ["t.py"], test_summary: "5 passed" });
    expect(normaliseFindings({ tests: { files: ["u.py"], summary: "ok" } })).toMatchObject({ test_files: ["u.py"], test_summary: "ok" });
  });

  it("takes anything else as nothing", () => {
    expect(normaliseFindings(null)).toEqual({ findings: [], test_files: [], test_summary: null });
    expect(normaliseFindings("x")).toEqual({ findings: [], test_files: [], test_summary: null });
  });
});
