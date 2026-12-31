import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ActionRun, CodeStep, CodeWork, Incident, Plan, Solution } from "../api/types";
import { clock, CODE_POLL_MS, liveProgress, LiveProgress } from "./code";
import { buildSummary, codeFixDecision, codeFixProgress, prLink, SummaryCard, tabOf, type SummaryInput } from "./summary";
import { timelineSentence } from "./wording";

const incident = (over: Partial<Incident> = {}): Incident =>
  ({ id: "i1", status: "OPEN", summary: "Cart total is too low.", rule_id: "U01", close_reason: null, ...over }) as Incident;

const work = (over: Partial<CodeWork> = {}): CodeWork =>
  ({
    status: "CODING",
    created_at: "2026-11-12T10:00:00Z",
    updated_at: "2026-11-12T10:05:00Z",
    pr_url: null,
    mr_url: null,
    pr_number: null,
    open_question: null,
    approval: { approver: "meera@rite.digital" },
    watch: null,
    ...over,
  }) as CodeWork;

const input = (over: Partial<SummaryInput> = {}): SummaryInput => ({
  incident: incident(),
  solution: { cause: "The total drops the last item. The app never adds it." } as Solution,
  plans: [],
  runs: [],
  work: null,
  can: { approve: true, manage: true },
  ...over,
});

describe("the summary at the top of an incident", () => {
  it("says what happened from the diagnosis, not the detection summary", () => {
    expect(buildSummary(input()).happened).toBe("The total drops the last item. The app never adds it.");
    expect(buildSummary(input({ solution: null })).happened).toBe("Cart total is too low.");
  });

  it("asks for an approval with one button that opens the Fix tab", () => {
    const s = buildSummary(input({ incident: incident({ status: "AWAITING_APPROVAL" }) }));
    expect(s.primary).toEqual({ kind: "tab", label: "Review and approve the fix", tab: "fix" });
    expect(s.needs).toMatch(/approve or reject/);
  });

  it("asks for a code fix approval, and for nobody when the role cannot approve", () => {
    const waiting = incident({ status: "AWAITING_CODE_FIX" });
    expect(buildSummary(input({ incident: waiting })).primary).toMatchObject({ kind: "tab", tab: "fix" });
    expect(buildSummary(input({ incident: waiting, can: { approve: false, manage: true } })).primary).toEqual({ kind: "none", label: "Waiting for an approver" });
  });

  it("says why an incident was logged only and offers to ask for a code fix", () => {
    const s = buildSummary(input({ incident: incident({ status: "LOGGED_ONLY", logged_only_reason: "No plan: nothing fits." }) }));
    expect(s.loggedOnly).toBe("No plan: nothing fits.");
    expect(s.primary).toEqual({ kind: "ask_code_fix", label: "Ask for a code fix anyway" });
    expect(buildSummary(input({ incident: incident({ status: "LOGGED_ONLY" }), can: { approve: false, manage: true } })).primary.kind).toBe("none");
  });

  it("puts a question from an agent first, as the one thing that needs you", () => {
    const s = buildSummary(input({ work: work({ status: "NEEDS_INFO", open_question: { id: "q", question: "Which database do the tests use?", stage: "coder", asked_at: null, reminder: false } }) }));
    expect(s.primary).toEqual({ kind: "tab", label: "Answer the question", tab: "fix" });
    expect(s.needs).toContain("Which database do the tests use?");
  });

  it("asks to confirm an environment problem is fixed", () => {
    expect(buildSummary(input({ work: work({ status: "ENVIRONMENT_ISSUE" }) })).primary).toMatchObject({ label: "Confirm it is fixed" });
  });

  it("links the pull request once the change is ready for review", () => {
    const s = buildSummary(input({ work: work({ status: "DONE", pr_url: "https://github.com/rite/x/pull/7", pr_number: 7 }) }));
    expect(s.primary).toEqual({ kind: "link", label: "View the pull request", href: "https://github.com/rite/x/pull/7" });
    expect(s.pr).toEqual({ href: "https://github.com/rite/x/pull/7", label: "Pull request #7" });
  });

  it("needs nothing from you while a code fix runs or has been resolved", () => {
    expect(buildSummary(input({ work: work({ status: "CODING" }) })).primary.kind).toBe("none");
    const done = buildSummary(input({ incident: incident({ status: "RESOLVED" }), work: work({ status: "RESOLVED", pr_number: 7, pr_url: "https://github.com/rite/x/pull/7" }) }));
    expect(done.did).toBe("A code fix was approved by meera@rite.digital and handed to the SDLC service: pull request #7 opened, merged, deployed, verified.");
    expect(done.next).toMatch(/7 days/);
  });

  it("says a failed code fix ended and what a person does", () => {
    const s = buildSummary(input({ work: work({ status: "FAILED" }) }));
    expect(s.did).toMatch(/but it ended: failed/);
    expect(s.primary).toMatchObject({ label: "See what happened" });
  });

  it("names the action that ran on an incident without a code fix", () => {
    const run = { action_code: "A01", status: "succeeded" } as ActionRun;
    const s = buildSummary(input({ incident: incident({ status: "RESOLVED" }), runs: [run], actionName: () => "Re-queue table" }));
    expect(s.did).toBe("Ran A01 Re-queue table (succeeded).");
    expect(s.primary.kind).toBe("none");
  });

  it("asks a Suspected incident's reader to confirm or dismiss it", () => {
    expect(buildSummary(input({ incident: incident({ status: "SUSPECTED" }) })).primary).toMatchObject({ label: "Confirm or dismiss", tab: "overview" });
  });
});

describe("the summary card", () => {
  const noop = () => undefined;
  it("shows the four blocks and the button, which does what its kind says", () => {
    const onTab = vi.fn();
    const onAsk = vi.fn();
    const s = buildSummary(input({ incident: incident({ status: "AWAITING_CODE_FIX" }) }));
    render(<SummaryCard s={s} onTab={onTab} onAsk={onAsk} />);
    for (const h of ["What happened", "What Aegis did", "What happens next", "What needs you"]) expect(screen.getByText(h)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Review and approve the code fix" }));
    expect(onTab).toHaveBeenCalledWith("fix");
  });

  it("asks directly for a logged-only incident, with the reason in a sentence", () => {
    const onAsk = vi.fn();
    const s = buildSummary(input({ incident: incident({ status: "LOGGED_ONLY", logged_only_reason: "No plan: the evidence is thin." }) }));
    render(<SummaryCard s={s} onTab={noop} onAsk={onAsk} />);
    expect(screen.getByText(/Why it was logged only: No plan: the evidence is thin\./)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Ask for a code fix anyway" }));
    expect(onAsk).toHaveBeenCalled();
  });

  it("shows a disabled button when nothing is needed, and a link for the pull request", () => {
    const { unmount } = render(<SummaryCard s={buildSummary(input({ incident: incident({ status: "CLOSED" }) }))} onTab={noop} onAsk={noop} />);
    expect((screen.getByRole("button", { name: "Nothing needed from you" }) as HTMLButtonElement).disabled).toBe(true);
    unmount();
    render(<SummaryCard s={buildSummary(input({ work: work({ status: "DONE", pr_url: "https://github.com/rite/x/pull/7", pr_number: 7 }) }))} onTab={noop} onAsk={noop} />);
    expect(screen.getByRole("link", { name: "View the pull request" }).getAttribute("href")).toBe("https://github.com/rite/x/pull/7");
  });
});

describe("the helpers", () => {
  it("reads a tab from the address, and falls back to the Overview", () => {
    expect(tabOf("fix")).toBe("fix");
    expect(tabOf("audit")).toBe("audit");
    expect(tabOf("nope")).toBe("overview");
    expect(tabOf(null)).toBe("overview");
  });

  it("links only a web address, and says how far a code fix got", () => {
    expect(prLink(work({ pr_url: "local://noop/1" }))).toBeNull();
    expect(codeFixProgress(work({ status: "MERGED", pr_number: 3 }))).toBe("pull request #3 opened, merged");
    expect(codeFixProgress(work({ status: "CODING" }))).toBe("working on the change");
  });

  it("words the decision as a code change when a code fix exists, never as investigation only", () => {
    expect(codeFixDecision(work(), [])).toBe("No automatic runbook action - a code change was needed (code fix approved by meera@rite.digital)");
    expect(codeFixDecision(null, [{ plan_kind: "code_change_needed" } as Plan])).toMatch(/a code change is needed/);
    expect(codeFixDecision(null, [])).toBeNull();
  });

  it("words a code fix that was asked for anyway, with who and why", () => {
    const e = (data: Record<string, unknown>) => ({ type: "CODE_CHANGE_NEEDED", data }) as never;
    expect(timelineSentence(e({ asked_anyway: true, requested_by: "ravi@rite.digital", reason: "Diagnose found it in the code" }))).toBe(
      "ravi@rite.digital asked for a code fix anyway: Diagnose found it in the code; it waits for someone else to approve it",
    );
  });
});

describe("live progress of a code fix", () => {
  const step = (id: number, stage: string, at: string): CodeStep => ({ id, stage, round: 1, kind: "decision", input: {}, output: {}, rationale: `why ${id}`, decision: `did ${id}`, at });

  it("names the agent of the latest step, since when it has been there, and that step", () => {
    const p = liveProgress(work(), [step(1, "planner", "2026-11-12T10:00:10Z"), step(2, "coder", "2026-11-12T10:01:00Z"), step(3, "coder", "2026-11-12T10:02:00Z")]);
    expect(p.agent).toBe("Coder");
    expect(p.since).toBe("2026-11-12T10:01:00Z");
    expect(p.last?.decision).toBe("did 3");
  });

  it("falls back to the agent the status names before any step arrives", () => {
    expect(liveProgress(work({ status: "PRE_QA" }), []).agent).toBe("Pre QA");
    expect(liveProgress(work({ status: "PRE_QA" }), []).since).toBe("2026-11-12T10:00:00Z");
  });

  it("polls every five seconds and prints elapsed time", () => {
    expect(CODE_POLL_MS).toBe(5000);
    expect(clock(58)).toBe("58s");
    expect(clock(252)).toBe("4m 12s");
    expect(clock(3720)).toBe("1h 02m");
  });

  it("shows the active agent, elapsed times and the latest step, and ticks", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-11-12T10:04:12Z"));
    render(<LiveProgress work={work()} steps={[step(1, "coder", "2026-11-12T10:03:00Z")]} />);
    expect(screen.getByText("Coder is working")).toBeTruthy();
    expect(screen.getByText(/1m 12s in this step · 4m 12s in all/)).toBeTruthy();
    expect(screen.getByText("did 1 (why 1)", { exact: false })).toBeTruthy();
    vi.advanceTimersByTime(3000);
    return Promise.resolve().then(() => {
      vi.useRealTimers();
    });
  });
});
