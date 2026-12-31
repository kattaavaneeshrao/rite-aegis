import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { CodeWatch, CodeDiff, CodeFindings, CodeQuestion, CodeStep, CodeWork, Incident } from "../api/types";

const fetchCodeWork = vi.fn();
const fetchCodeSteps = vi.fn();
const fetchCodeQuestions = vi.fn();
const fetchCodeDiff = vi.fn();
const fetchCodeFindings = vi.fn();
const approveCodeFix = vi.fn();
const rejectCodeFix = vi.fn();
const answerCodeQuestion = vi.fn();
const cancelCode = vi.fn();
const confirmEnvironmentResolved = vi.fn();
const fetchTimeline = vi.fn();
const requestCodeChanges = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let canApprove = true;

vi.mock("../api/sdlc", async (original) => ({
  ...(await original<typeof import("../api/sdlc")>()),
  fetchCodeWork: (...a: unknown[]) => fetchCodeWork(...a),
  fetchCodeSteps: (...a: unknown[]) => fetchCodeSteps(...a),
  fetchCodeQuestions: (...a: unknown[]) => fetchCodeQuestions(...a),
  fetchCodeDiff: (...a: unknown[]) => fetchCodeDiff(...a),
  fetchCodeFindings: (...a: unknown[]) => fetchCodeFindings(...a),
  approveCodeFix: (...a: unknown[]) => approveCodeFix(...a),
  rejectCodeFix: (...a: unknown[]) => rejectCodeFix(...a),
  answerCodeQuestion: (...a: unknown[]) => answerCodeQuestion(...a),
  cancelCode: (...a: unknown[]) => cancelCode(...a),
  confirmEnvironmentResolved: (...a: unknown[]) => confirmEnvironmentResolved(...a),
  requestCodeChanges: (...a: unknown[]) => requestCodeChanges(...a),
}));
vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchTimeline: (...a: unknown[]) => fetchTimeline(...a),
}));
vi.mock("../session", () => ({
  useSession: () => ({ can: { approve: canApprove, manage: true }, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...a: unknown[]) => ask(...a), toast }) }));

import { parseUnifiedDiff } from "./diff";
import { CodePanel } from "./code";

const ID = "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23";
const MR = "https://github.com/rite/ritesync/pull/42";

const work = (over: Partial<CodeWork> = {}): CodeWork => ({
  work_item_id: "wi1",
  status: "CODING",
  round: 1,
  max_rounds: 3,
  not_reproduced: false,
  mr_url: null,
  incident_id: "i1",
  not_reproduced_reason: null,
  approval: { approval_id: "ap1",
  approver: "a@x",
  requester: "r@x",
  reason: "ok",
  approved_at: "x" },
  repository: "rite/x",
  base_branch: "main",
  open_question: null,
  end_reason: null,
  end_detail: null,
  summary: null,
  attempts: 1,
  last_error: null,
  next_attempt_at: null,
  work_item_count: 1,
  created_at: "x",
  updated_at: new Date(Date.now() - 60_000).toISOString(),
  ...over,
});

const step = (id: number, over: Partial<CodeStep> = {}): CodeStep => ({
  id,
  stage: "planner",
  round: 1,
  kind: "decision",
  input: {},
  rationale: "The fault is in the total.",
  decision: "Change shop/total.py",
  output: {},
  at: "2026-11-03T10:00:00Z",
  ...over,
});

const question = (over: Partial<CodeQuestion> = {}): CodeQuestion => ({
  id: "q1",
  stage: "coder",
  round: 1,
  question: "Which database do the tests use?",
  asked_at: new Date(Date.now() - 120_000).toISOString(),
  answered_at: null,
  answer: null,
  answered_by: null,
  ...over,
});

const DIFF = `diff --git a/shop/total.py b/shop/total.py
--- a/shop/total.py
+++ b/shop/total.py
@@ -1,2 +1,2 @@
-    return sum(items)
+    return sum(i.price for i in items)
 # end
`;
const diff = (): CodeDiff => ({ files: parseUnifiedDiff(DIFF), truncated: false });
const findings = (over: Partial<CodeFindings> = {}): CodeFindings => ({ findings: [], test_files: [], test_summary: null, ...over });

/** Clicks and lets what the click starts finish. (Waiting for the element happens outside act.) */
const click = (el: HTMLElement) =>
  act(async () => {
    fireEvent.click(el);
  });

let client: QueryClient;
function panel(status: Incident["status"] = "AWAITING_CODE_FIX") {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CodePanel i={{ id: ID, status }} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  for (const m of [fetchCodeWork, fetchCodeSteps, fetchCodeQuestions, fetchCodeDiff, fetchCodeFindings, approveCodeFix, rejectCodeFix, answerCodeQuestion, cancelCode, requestCodeChanges, confirmEnvironmentResolved, fetchTimeline, ask])
    m.mockReset();
  toast.mockReset();
  canApprove = true;
  fetchCodeWork.mockResolvedValue(work());
  fetchCodeSteps.mockResolvedValue([]);
  fetchCodeQuestions.mockResolvedValue([]);
  fetchCodeDiff.mockResolvedValue({ files: [], truncated: false });
  fetchCodeFindings.mockResolvedValue(findings());
  approveCodeFix.mockResolvedValue({});
  rejectCodeFix.mockResolvedValue({});
  answerCodeQuestion.mockResolvedValue({});
  cancelCode.mockResolvedValue({});
  requestCodeChanges.mockResolvedValue({});
});

afterEach(() => vi.useRealTimers());

describe("the Code section before a code fix is sent", () => {
  it("says no code fix was requested, and offers nothing, for an incident that is not waiting for one", async () => {
    fetchCodeWork.mockResolvedValue(null);
    panel("VERIFYING");
    expect(await screen.findByText("No code fix requested yet.")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
    // nothing else is read until there is work
    expect(fetchCodeSteps).not.toHaveBeenCalled();
    expect(fetchCodeDiff).not.toHaveBeenCalled();
  });

  it("offers Approve and Reject while the incident waits for a code fix", async () => {
    fetchCodeWork.mockResolvedValue(null);
    panel();
    expect(await screen.findByText("No code fix requested yet.")).toBeTruthy();
    expect(screen.getByText("Waiting for a decision")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Approve code fix/ })).toBeTruthy();
    expect(screen.getByRole("button", { name: /Reject code fix/ })).toBeTruthy();
  });

  it("offers Approve again when a code fix ended and Planning asks for a new one, and keeps the last one shown", async () => {
    // seen live: after a failed fix the incident waited again, but the panel showed only the failed fix, no Approve
    fetchCodeWork.mockResolvedValue(work({ status: "FAILED" }));
    panel("AWAITING_CODE_FIX");
    expect(await screen.findByRole("button", { name: /Approve code fix/ })).toBeTruthy();
    expect(screen.getByText("Previous code fix")).toBeTruthy();
    expect(screen.getByText(/The last code fix ended/)).toBeTruthy();
  });

  it("does not offer Approve for an ended fix once the incident has moved on", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "FAILED" }));
    panel("OPEN");
    expect(await screen.findByText("Failed")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Approve code fix/ })).toBeNull();
  });

  it("asks for a reason, approves with it and reads the work again", async () => {
    fetchCodeWork.mockResolvedValue(null);
    ask.mockResolvedValue("The fix is the right one");
    panel();
    await click(await screen.findByRole("button", { name: /Approve code fix/ }));
    expect((ask.mock.calls[0]![0] as { title: string; reason: string; ok: string }).title).toBe("Approve this code fix?");
    expect(ask.mock.calls[0]![0]).toMatchObject({ reason: "Reason", ok: "Approve" });
    expect(approveCodeFix).toHaveBeenCalledWith(ID, "The fix is the right one");
    expect(toast).toHaveBeenCalledWith("Approved: the code fix is sent to the SDLC service.", "ok");
    await waitFor(() => expect(fetchCodeWork.mock.calls.length).toBeGreaterThan(1));
  });

  it("asks for a reason and rejects with it", async () => {
    fetchCodeWork.mockResolvedValue(null);
    ask.mockResolvedValue("Not a code problem");
    panel();
    await click(await screen.findByRole("button", { name: /Reject code fix/ }));
    expect((ask.mock.calls[0]![0] as { title: string }).title).toBe("Reject this code fix?");
    expect(rejectCodeFix).toHaveBeenCalledWith(ID, "Not a code problem");
    expect(toast).toHaveBeenCalledWith("Rejected: nothing is sent.", "info");
  });

  it("does nothing when the dialog is cancelled", async () => {
    fetchCodeWork.mockResolvedValue(null);
    ask.mockResolvedValue(null);
    panel();
    await click(await screen.findByRole("button", { name: /Approve code fix/ }));
    expect(approveCodeFix).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("shows a 409 as information: already decided, and any other conflict in the service's words", async () => {
    fetchCodeWork.mockResolvedValue(null);
    ask.mockResolvedValue("Fine by me");
    approveCodeFix.mockRejectedValueOnce(new ApiError("Already decided", "ALREADY_DECIDED", 409, { decided_by: "carol@example.com" }));
    panel();
    await click(await screen.findByRole("button", { name: /Approve code fix/ }));
    expect(toast).toHaveBeenCalledWith("It was already decided: carol@example.com.", "info");

    approveCodeFix.mockRejectedValueOnce(new ApiError("You raised this incident, so someone else must approve the code fix.", "FOUR_EYES", 409));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Approve code fix/ }));
    });
    expect(toast).toHaveBeenLastCalledWith("You raised this incident, so someone else must approve the code fix.", "info");
  });

  it("explains a refused code fix when no repository is set, with a link to set it", async () => {
    fetchCodeWork.mockResolvedValue(null);
    ask.mockResolvedValue("Fine by me");
    approveCodeFix.mockRejectedValueOnce(new ApiError("No code repository is set", "NO_REPOSITORY", 409));
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <CodePanel i={{ id: ID, status: "AWAITING_CODE_FIX", product: "RITESYNC", environment: "PROD" }} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await click(await screen.findByRole("button", { name: /Approve code fix/ }));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("no code repository set for PROD");
    expect(within(alert).getByRole("link", { name: "Set the code repository" }).getAttribute("href")).toBe("/apps/RITESYNC/PROD#code-repository");
    expect(toast).not.toHaveBeenCalled();
  });

  it("shows any other failure as an error", async () => {
    fetchCodeWork.mockResolvedValue(null);
    ask.mockResolvedValue("Fine by me");
    rejectCodeFix.mockRejectedValue(new ApiError("No.", "FORBIDDEN", 403));
    panel();
    await click(await screen.findByRole("button", { name: /Reject code fix/ }));
    expect(toast).toHaveBeenCalledWith("No.", "bad");
  });

  it("offers no buttons to someone who cannot approve", async () => {
    canApprove = false;
    fetchCodeWork.mockResolvedValue(null);
    panel();
    expect(await screen.findByText(/Your role doesn't approve code fixes/)).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("says when the work could not be read", async () => {
    fetchCodeWork.mockRejectedValue(new ApiError("Boom", "INTERNAL", 500));
    panel();
    expect(await screen.findByText(/Boom/)).toBeTruthy();
  });
});

describe("the Code section while the work runs", () => {
  it("shows the status, the round of three, and the step log", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "CODING", round: 2 }));
    fetchCodeSteps.mockResolvedValue([step(1), step(2, { stage: "qa", decision: "Write tests/test_total.py", rationale: "A test shows the fault.", kind: "tool_call", output: { files: 1 } })]);
    panel();
    expect(await screen.findByText("Working on the change")).toBeTruthy();
    expect(screen.getByText("Round 2 of 3")).toBeTruthy();
    expect(screen.getByText("No merge request yet.")).toBeTruthy();
    expect(await screen.findByText("Step log (2)")).toBeTruthy();
    expect(screen.getByText("Change shop/total.py")).toBeTruthy();
    expect(screen.getByText("Planner")).toBeTruthy();
    expect(screen.getByText("QA test writer")).toBeTruthy();
    expect(screen.getByText("The fault is in the total.")).toBeTruthy();
    expect(screen.getByText(/"files": 1/)).toBeTruthy();
    expect(screen.queryByText("Not reproduced")).toBeNull();
  });

  it("reads the work and its parts again every 10 seconds while it is active", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    panel();
    await screen.findByText("Working on the change");
    await waitFor(() => expect(fetchCodeSteps).toHaveBeenCalledTimes(1));
    const before = { work: fetchCodeWork.mock.calls.length, steps: fetchCodeSteps.mock.calls.length, diff: fetchCodeDiff.mock.calls.length };
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_500);
    });
    expect(fetchCodeWork.mock.calls.length).toBeGreaterThan(before.work);
    expect(fetchCodeSteps.mock.calls.length).toBeGreaterThan(before.steps);
    expect(fetchCodeDiff.mock.calls.length).toBeGreaterThan(before.diff);
  });

  it("stops reading again once the work has ended", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchCodeWork.mockResolvedValue(work({ status: "RESOLVED", mr_url: MR }));
    panel();
    await screen.findByText("Resolved");
    await waitFor(() => expect(fetchCodeSteps).toHaveBeenCalledTimes(1));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    expect(fetchCodeWork).toHaveBeenCalledTimes(1);
    expect(fetchCodeSteps).toHaveBeenCalledTimes(1);
  });

  it("looks again every 10 seconds for an incident waiting for approval, until the work appears", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchCodeWork.mockResolvedValue(null);
    panel();
    await screen.findByText("No code fix requested yet.");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_500);
    });
    expect(fetchCodeWork.mock.calls.length).toBeGreaterThan(1);
  });

  it("shows the diff with its files, and the tests and findings, each in its own part", async () => {
    fetchCodeDiff.mockResolvedValue(diff());
    fetchCodeFindings.mockResolvedValue(
      findings({
        test_files: ["tests/test_total.py"],
        test_summary: "12 passed, 0 failed",
        findings: [
          { source: "reviewer", severity: "minor", path: "shop/total.py", line: 3, message: "Name the loop variable" },
          { source: "semgrep", severity: "blocker", path: null, line: null, message: "Hard-coded secret" },
        ],
      }),
    );
    panel();
    expect(await screen.findByText("1 file changed")).toBeTruthy();
    expect(screen.getByText("shop/total.py")).toBeTruthy();
    expect(screen.getByText("return sum(i.price for i in items)")).toBeTruthy();
    expect(await screen.findByText("tests/test_total.py")).toBeTruthy();
    expect(screen.getByText("12 passed, 0 failed")).toBeTruthy();
    const rows = within(screen.getByText("Findings (2)").parentElement as HTMLElement).getAllByRole("row");
    // the header, then the blocker before the minor finding
    expect(rows[1]!.textContent).toContain("Hard-coded secret");
    expect(rows[1]!.textContent).toContain("blocker");
    expect(rows[2]!.textContent).toContain("shop/total.py:3");
    expect(rows[2]!.textContent).toContain("Name the loop variable");
  });

  it("says when there are no findings and no tests yet", async () => {
    panel();
    expect(await screen.findByText("No findings from the scanners or the Reviewer.")).toBeTruthy();
    expect(screen.getByText("No tests recorded yet.")).toBeTruthy();
    expect(screen.getByText("No changes yet.")).toBeTruthy();
  });

  it("shows a part that could not be read where it would be, and the rest still works", async () => {
    fetchCodeSteps.mockRejectedValue(new ApiError("The step log is down", "INTERNAL", 500));
    fetchCodeDiff.mockResolvedValue(diff());
    panel();
    expect(await screen.findByText(/The step log is down/)).toBeTruthy();
    expect(await screen.findByText("1 file changed")).toBeTruthy();
  });
});

describe("a question the work is waiting on", () => {
  beforeEach(() => {
    fetchCodeWork.mockResolvedValue(work({ status: "NEEDS_INFO" }));
    fetchCodeQuestions.mockResolvedValue([question({ id: "q0", question: "Which branch?", answered_at: "2026-11-03T09:00:00Z", answer: "main", answered_by: "jane.doe@rite.digital" }), question()]);
  });

  it("shows the open question and sends the answer with its id", async () => {
    panel();
    const box = await screen.findByRole("group", { name: "Open question" });
    expect(within(box).getByText("The Coder needs an answer")).toBeTruthy();
    expect(within(box).getByText("Which database do the tests use?")).toBeTruthy();
    const send = within(box).getByRole("button", { name: /Send answer/ }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.change(within(box).getByLabelText("Your answer"), { target: { value: "  PostgreSQL 16  " } });
    await act(async () => {
      fireEvent.click(send);
    });
    expect(answerCodeQuestion).toHaveBeenCalledWith(ID, "q1", "  PostgreSQL 16  ");
    expect(toast).toHaveBeenCalledWith("Answer sent: work goes on.", "ok");
    await waitFor(() => expect(fetchCodeQuestions.mock.calls.length).toBeGreaterThan(1));
  });

  it("lists the questions already answered, apart from the open one", async () => {
    panel();
    await screen.findByRole("group", { name: "Open question" });
    expect(await screen.findByText("Questions already answered (1)")).toBeTruthy();
    expect(screen.getByText("Which branch?")).toBeTruthy();
    expect(screen.getByText("jane.doe@rite.digital:")).toBeTruthy();
  });

  it("shows a refused answer (409) as information", async () => {
    answerCodeQuestion.mockRejectedValue(new ApiError("This question was already answered.", "no_open_question", 409));
    panel();
    const box = await screen.findByRole("group", { name: "Open question" });
    fireEvent.change(within(box).getByLabelText("Your answer"), { target: { value: "PostgreSQL" } });
    await act(async () => {
      fireEvent.click(within(box).getByRole("button", { name: /Send answer/ }));
    });
    expect(toast).toHaveBeenCalledWith("This question was already answered.", "info");
  });

  it("gives someone who cannot approve the question but no box", async () => {
    canApprove = false;
    panel();
    const box = await screen.findByRole("group", { name: "Open question" });
    expect(within(box).getByText("Which database do the tests use?")).toBeTruthy();
    expect(within(box).queryByLabelText("Your answer")).toBeNull();
    expect(within(box).getByText(/Your role doesn't answer questions/)).toBeTruthy();
  });
});

const watchOf = (over: Partial<CodeWatch> = {}): CodeWatch => ({
  status: "watching",
  started_at: new Date(Date.now() - 86_400_000).toISOString(),
  watching_until: new Date(Date.now() + 6 * 86_400_000 + 3_600_000).toISOString(),
  check_every_seconds: 3600,
  checks_done: 24,
  last_check_at: new Date(Date.now() - 300_000).toISOString(),
  last_check: { recurred: false, sentence: "No sign of the error in the last hour" },
  ended_at: null,
  error_signature: "sig",
  merge_sha: "abc",
  pr_url: MR,
  earlier_reopens: 0,
  knowledge_written: false,
  ledger_notified: false,
  last_error: null,
  ...over,
});

describe("Oversight's 7-day watch", () => {
  const stepState = () => document.querySelector('[data-step="watch"]')!.getAttribute("data-state");
  const show = async (w: CodeWatch | null | undefined) => {
    fetchCodeWork.mockResolvedValue(work({ status: "RESOLVED", mr_url: MR, watch: w }));
    panel();
    await screen.findByText("Resolved");
  };

  it("leaves the step pending when there is no watch", async () => {
    await show(null);
    expect(stepState()).toBe("pending");
    expect(screen.queryByRole("group", { name: "7-day watch" })).toBeNull();
  });

  it("makes the step current while watching, with the end time, the checks and the last check", async () => {
    await show(watchOf());
    expect(stepState()).toBe("current");
    const box = screen.getByRole("group", { name: "7-day watch" });
    expect(within(box).getByText(/watching the deployed fix/)).toBeTruthy();
    expect(box.textContent).toMatch(/in 6d/);
    expect(box.textContent).toMatch(/24 checks done/);
    expect(box.textContent).toMatch(/No sign of the error in the last hour/);
  });

  it("says no check has run yet", async () => {
    await show(watchOf({ checks_done: 0, last_check: null, last_check_at: null }));
    expect(screen.getByRole("group", { name: "7-day watch" }).textContent).toMatch(/no check has run yet/);
  });

  it("marks the step done when closed, and is honest about the knowledge entry and the ledger", async () => {
    await show(watchOf({ status: "closed", checks_done: 168, ended_at: new Date().toISOString(), knowledge_written: true, ledger_notified: false }));
    expect(stepState()).toBe("done");
    const t = screen.getByRole("group", { name: "7-day watch" }).textContent!;
    expect(t).toMatch(/closed with no recurrence after 168 checks/);
    expect(t).toMatch(/knowledge base entry was written/);
    expect(t).toMatch(/ledger is not closed yet/);
  });

  it("says both closing steps are done when they are", async () => {
    await show(watchOf({ status: "closed", ended_at: new Date().toISOString(), knowledge_written: true, ledger_notified: true }));
    expect(screen.getByRole("group", { name: "7-day watch" }).textContent).toMatch(/SDLC ledger is closed/);
  });

  it("warns that a reopened error needs a new fix approval", async () => {
    await show(watchOf({ status: "reopened", last_check: { recurred: true, sentence: "Same error at 10:00" } }));
    expect(stepState()).toBe("attention");
    const t = screen.getByRole("group", { name: "7-day watch" }).textContent!;
    expect(t).toMatch(/The error came back: a new fix needs approval/);
    expect(t).toMatch(/Same error at 10:00/);
  });

  it("warns that a flagged error needs a person", async () => {
    await show(watchOf({ status: "flagged", earlier_reopens: 1 }));
    expect(stepState()).toBe("attention");
    const t = screen.getByRole("group", { name: "7-day watch" }).textContent!;
    expect(t).toMatch(/came back again: a person must look/);
    expect(t).toMatch(/Earlier watches/);
  });
});

describe("the end states and the merge request", () => {
  it("links the merge request once it is resolved, and offers no actions", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "RESOLVED", mr_url: MR }));
    panel();
    const link = await screen.findByRole("link", { name: "View on GitHub" });
    expect(link.getAttribute("href")).toBe(MR);
    expect(link.getAttribute("rel")).toContain("noopener");
    expect(link.getAttribute("target")).toBe("_blank");
    expect(screen.getByText("Resolved")).toBeTruthy();
    expect(screen.getByText(/7-day watch follows/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Request changes/ })).toBeNull();
  });

  it("does not link anything that is not a web address", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "PR_OPEN", mr_url: "javascript:alert(1)" }));
    panel();
    await screen.findByText("Merge request open, checks running");
    expect(screen.queryByRole("link", { name: "View on GitHub" })).toBeNull();
  });

  it("shows a merge request without a web address as text (the service's local host), not as missing", async () => {
    // seen live: a merged fix on the no-op host read "No merge request yet."
    const local = "local://rite/tiny/pull/1?branch=aegis/fix-1";
    fetchCodeWork.mockResolvedValue(work({ status: "MERGED", mr_url: local }));
    panel();
    expect(await screen.findByText(local)).toBeTruthy();
    expect(screen.queryByText("No merge request yet.")).toBeNull();
    expect(screen.queryByRole("link", { name: "View on GitHub" })).toBeNull();
  });

  it("takes the tests QA added from the change summary when the findings list has none", async () => {
    // seen live: /code/findings is a plain list (API-v2.md), so its test_files were always empty
    fetchCodeWork.mockResolvedValue(
      work({ status: "MERGED", summary: { test_files: ["test_sub.py"], red_evidence: "F [100%] 1 failed" } }),
    );
    panel();
    expect(await screen.findByText("test_sub.py")).toBeTruthy();
    expect(screen.getByText("It failed on the code before the fix, and passes with it.")).toBeTruthy();
    expect(screen.queryByText("No tests recorded yet.")).toBeNull();
  });

  it("shows a cancelled fix with its note and no actions", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "CANCELLED" }));
    panel();
    expect(await screen.findByText("Cancelled")).toBeTruthy();
    expect(screen.getByText("The code fix was cancelled. Nothing more runs for it.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
  });

  it("says a failed fix has no merge request to merge, and a closed one goes back to Planning", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "FAILED", round: 3 }));
    const first = panel();
    expect(await screen.findByText(/ended without a merge request to merge/)).toBeTruthy();
    expect(screen.getByText("Round 3 of 3")).toBeTruthy();
    first.unmount();
    client.clear();
    fetchCodeWork.mockResolvedValue(work({ status: "CLOSED", mr_url: MR }));
    panel();
    expect(await screen.findByText(/closed without merging\. The incident goes back to Decision/)).toBeTruthy();
  });

  it("shows the not reproduced badge and says what it means for the review", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "PR_OPEN", not_reproduced: true }));
    panel();
    expect((await screen.findAllByText("Not reproduced")).length).toBeGreaterThan(0);
    expect(screen.getByText(/no failing test to prove it/)).toBeTruthy();
    expect(await screen.findByText("None: no test could reproduce the fault.")).toBeTruthy();
  });
});

describe("asking for changes and cancelling", () => {
  it("offers Request changes only once the work is done, and sends the text", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "DONE", mr_url: MR }));
    panel();
    await screen.findByText("Ready for review");
    expect(screen.getByText(/reviewed and merged on GitHub/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Request changes/ }));
    const send = screen.getByRole("button", { name: /Send changes/ }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("What should change?"), { target: { value: "Handle an empty basket" } });
    await act(async () => {
      fireEvent.click(send);
    });
    expect(requestCodeChanges).toHaveBeenCalledWith(ID, "Handle an empty basket");
    expect(toast).toHaveBeenCalledWith("Sent: the code goes back to the SDLC service for another round.", "ok");
    await waitFor(() => expect(screen.queryByLabelText("What should change?")).toBeNull());
  });

  it("keeps the form and shows a refusal (409) as information", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "DONE", mr_url: MR }));
    requestCodeChanges.mockRejectedValue(new ApiError("The work is not done.", "not_done", 409));
    panel();
    fireEvent.click(await screen.findByRole("button", { name: /Request changes/ }));
    fireEvent.change(screen.getByLabelText("What should change?"), { target: { value: "Handle an empty basket" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Send changes/ }));
    });
    expect(toast).toHaveBeenCalledWith("The work is not done.", "info");
    expect(screen.getByLabelText("What should change?")).toBeTruthy();
  });

  it("does not offer Request changes while the work is still running", async () => {
    panel();
    await screen.findByText("Working on the change");
    expect(screen.queryByRole("button", { name: /Request changes/ })).toBeNull();
  });

  it("asks for a reason and cancels with it", async () => {
    ask.mockResolvedValue("Wrong approach");
    panel();
    await click(await screen.findByRole("button", { name: /Cancel/ }));
    expect((ask.mock.calls[0]![0] as { title: string; ok: string }).title).toBe("Cancel this code fix?");
    expect(cancelCode).toHaveBeenCalledWith(ID, "Wrong approach");
    expect(toast).toHaveBeenCalledWith("Cancelled: nothing more runs for this code fix.", "info");
  });

  it("does not cancel when the dialog is closed, and shows a 409 as information", async () => {
    ask.mockResolvedValueOnce(null);
    panel();
    await click(await screen.findByRole("button", { name: /Cancel/ }));
    expect(cancelCode).not.toHaveBeenCalled();

    ask.mockResolvedValueOnce("Wrong approach");
    cancelCode.mockRejectedValue(new ApiError("It already ended another way.", "already_finished", 409));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Cancel/ }));
    });
    expect(toast).toHaveBeenCalledWith("It already ended another way.", "info");
  });

  it("offers neither to someone who cannot approve", async () => {
    canApprove = false;
    fetchCodeWork.mockResolvedValue(work({ status: "DONE", mr_url: MR }));
    panel();
    await screen.findByText("Ready for review");
    expect(screen.queryByRole("button", { name: /Cancel/ })).toBeNull();
    expect(screen.queryByRole("button", { name: /Request changes/ })).toBeNull();
  });
});

describe("the v5 flow in the Code tab", () => {
  const ISSUE = {
    seq: 5,
    type: "CODE_FIX_ENVIRONMENT_ISSUE",
    occurred_at: "2026-11-12T10:00:00Z",
    actor: "system",
    actor_type: "system",
    data: { summary: "The database host is unreachable", suggested_fix: "Restart the database service", evidence: "connection refused" },
  };
  beforeEach(() => {
    fetchTimeline.mockResolvedValue([ISSUE]);
    confirmEnvironmentResolved.mockResolvedValue({});
  });

  it("shows the steps with the current one marked", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "POST_QA" }));
    panel("EXECUTING");
    const list = await screen.findByRole("list", { name: "Code fix steps" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(12);
    expect(list.querySelector('[data-step="post_qa"]')?.getAttribute("data-state")).toBe("current");
    expect(list.querySelector('[data-step="resolved"]')?.getAttribute("data-state")).toBe("pending");
  });

  it("shows Pre QA's findings and a Confirm resolved button for an environment issue, and calls the endpoint with the note", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "ENVIRONMENT_ISSUE" }));
    panel("EXECUTING");
    expect(await screen.findByText("The database host is unreachable")).toBeTruthy();
    expect(screen.getByText(/Restart the database service/)).toBeTruthy();
    expect(screen.getByText("connection refused")).toBeTruthy();
    fireEvent.change(screen.getByLabelText("Note (optional)"), { target: { value: "Restarted it" } });
    await click(screen.getByRole("button", { name: /Confirm resolved/ }));
    await waitFor(() => expect(confirmEnvironmentResolved).toHaveBeenCalledWith(ID, "Restarted it"));
    expect(toast).toHaveBeenCalledWith(expect.stringMatching(/Confirmed/), "ok");
  });

  it("says in plain words that the app was down and the problem was reproduced in a sandbox, with the likely causes", async () => {
    fetchTimeline.mockResolvedValue([
      {
        ...ISSUE,
        data: {
          ...ISSUE.data,
          reproduced_on: "sandbox (app down)",
          app_down: { deployed_commit: "9f2c1ab", started_in_sandbox: true, likely_causes: ["a required setting or secret is missing"] },
        },
      },
    ]);
    fetchCodeWork.mockResolvedValue(work({ status: "ENVIRONMENT_ISSUE" }));
    panel("EXECUTING");
    const found = await screen.findByTestId("app-down-found");
    expect(found.textContent).toBe("The app was down, so Pre QA reproduced the problem by starting the same version in a sandbox. The version tried was 9f2c1ab.");
    expect(screen.getByText("a required setting or secret is missing")).toBeTruthy();
  });

  it("shows no app-down note for a problem seen on the live app", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "ENVIRONMENT_ISSUE" }));
    panel("EXECUTING");
    await screen.findByText("The database host is unreachable");
    expect(screen.queryByTestId("app-down-found")).toBeNull();
    expect(screen.queryByTestId("app-down-note")).toBeNull();
  });

  it("notes under the steps that the app was down, from the change summary or from Pre QA's step line", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "DONE", summary: { pre_qa: { reproduced_on: "sandbox (app down)" } } }));
    const first = panel("EXECUTING");
    expect((await screen.findByTestId("app-down-note")).textContent).toMatch(/starting the same version in a sandbox/);
    first.unmount();
    client.clear();
    fetchCodeWork.mockResolvedValue(work({ status: "PRE_QA" }));
    fetchCodeSteps.mockResolvedValue([
      { id: 1, stage: "pre_qa", round: 1, kind: "decision", input: {}, rationale: "", decision: "app down: the code could not be run in the sandbox (code-level pass)", output: {}, at: "2026-11-12T10:00:00Z" },
    ]);
    panel("EXECUTING");
    expect((await screen.findByTestId("app-down-note")).textContent).toMatch(/could not be started in a sandbox/);
  });

  it("says a 409 as information", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "ENVIRONMENT_ISSUE" }));
    confirmEnvironmentResolved.mockRejectedValue(new ApiError("The code fix is not waiting on its environment", "NOT_ENVIRONMENT_ISSUE", 409));
    panel("EXECUTING");
    await click(await screen.findByRole("button", { name: /Confirm resolved/ }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("The code fix is not waiting on its environment", "info"));
  });

  it("hides Confirm resolved from roles that cannot approve, and in every other status", async () => {
    canApprove = false;
    fetchCodeWork.mockResolvedValue(work({ status: "ENVIRONMENT_ISSUE" }));
    const first = panel("EXECUTING");
    await screen.findByText("The database host is unreachable");
    expect(screen.queryByRole("button", { name: /Confirm resolved/ })).toBeNull();
    first.unmount();
    canApprove = true;
    client.clear();
    fetchCodeWork.mockResolvedValue(work({ status: "POST_QA" }));
    panel("EXECUTING");
    await screen.findByRole("list", { name: "Code fix steps" });
    expect(screen.queryByRole("button", { name: /Confirm resolved/ })).toBeNull();
  });

  it("ends a non-reproducible problem with its own note and no button", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "NOT_REPRODUCIBLE" }));
    panel("EXECUTING");
    expect(await screen.findByText(/could not reproduce the problem, so no code was changed/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Confirm resolved/ })).toBeNull();
  });

  it("links the pull request as View on GitHub once it exists, in a new tab, with no approve-merge button", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "DONE", pr_url: MR, mr_url: MR, pr_number: 42 }));
    panel("EXECUTING");
    const link = await screen.findByRole("link", { name: /View on GitHub/ });
    expect(link.getAttribute("href")).toBe(MR);
    expect(link.getAttribute("target")).toBe("_blank");
    expect(link.getAttribute("rel")).toBe("noopener noreferrer");
    expect(screen.queryByRole("button", { name: /approve/i })).toBeNull();
  });

  it("shows no GitHub link before a pull request exists", async () => {
    fetchCodeWork.mockResolvedValue(work({ status: "CODING" }));
    panel("EXECUTING");
    await screen.findByText("No merge request yet.");
    expect(screen.queryByRole("link", { name: /View on GitHub/ })).toBeNull();
  });
});
