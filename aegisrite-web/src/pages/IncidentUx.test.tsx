import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeStep, CodeWork, Incident } from "../api/types";

let incident: Partial<Incident>;
let decisions: unknown[];
let steps: CodeStep[];
const fetchCodeWork = vi.fn();
const fetchCodeQuestions = vi.fn();
const requestCodeFix = vi.fn();
const answerCodeQuestion = vi.fn();
const ask = vi.fn();
const toast = vi.fn();

vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchIncident: () => Promise.resolve(incident),
  fetchTimeline: () => Promise.resolve([]),
  fetchPlans: () => Promise.resolve([{ round: 1, decision_id: "d1", decision_seq: 1, plan_kind: "code_change_needed", steps: [], code_change: "Fix the total", no_plan_reason: null, fit_score: 0.9, tier: "approve", instruction: null, outcome: "NO_ACTION", fit: null, created_at: "2026-11-12T10:00:00Z" }]),
  fetchIncidentApprovals: () => Promise.resolve([]),
  fetchDecisions: () => Promise.resolve(decisions),
  fetchRuns: () => Promise.resolve([]),
  fetchIncidentAudit: () => Promise.resolve([{ id: "b1", sequence_number: 29, event_type: "INCIDENT_DETECTED", timestamp: "2026-11-12T10:00:00Z", block_hash: "a".repeat(64), prev_hash: "b".repeat(64) }]),
  fetchSimilar: () => Promise.resolve({ incidents: [], note: null }),
  fetchSolution: () => Promise.resolve(null),
  fetchFeedback: () => Promise.resolve([]),
  fetchChat: () => Promise.resolve([]),
  fetchVerification: () => Promise.resolve(null),
  fetchResolution: () => Promise.resolve(null),
  fetchActions: () => Promise.resolve([]),
  fetchOversight: () => Promise.resolve([]),
}));
vi.mock("../api/sdlc", async (original) => ({
  ...(await original<typeof import("../api/sdlc")>()),
  fetchCodeWork: (...a: unknown[]) => fetchCodeWork(...a),
  fetchCodeSteps: () => Promise.resolve(steps),
  fetchCodeQuestions: (...a: unknown[]) => fetchCodeQuestions(...a),
  fetchCodeDiff: () => Promise.resolve({ files: [], truncated: false }),
  fetchCodeFindings: () => Promise.resolve({ findings: [], test_files: [], test_summary: null }),
  requestCodeFix: (...a: unknown[]) => requestCodeFix(...a),
  answerCodeQuestion: (...a: unknown[]) => answerCodeQuestion(...a),
}));
vi.mock("../api/queries", async (original) => ({
  ...(await original<typeof import("../api/queries")>()),
  useKillswitch: () => ({ data: { on: false } }),
}));
vi.mock("../session", () => ({
  useSession: () => ({ user: { email: "bob@example.com" }, can: { manage: true, approve: true }, withFreshSignIn: <T,>(a: () => Promise<T>) => a() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...a: unknown[]) => ask(...a), askDetailed: vi.fn(), toast }) }));

import { IncidentPage } from "./Incident";

const base = (over: Partial<Incident> = {}): Partial<Incident> => ({
  id: "inc1",
  incident_key: "INC-104",
  title: "Error rate 12/min on shop-totals.total, usually 2/min",
  summary: "The total ignores the last item.",
  product: "SHOP",
  environment: "E2E",
  status: "OPEN",
  priority: "HIGH",
  tier: "investigate",
  rule_id: "U01",
  entity: "shop-totals.total",
  detection_count: 1,
  last_seen_at: "2026-11-12T10:00:00Z",
  first_seen_at: "2026-11-12T09:00:00Z",
  duration_seconds: 60,
  diagnostic_pack: {},
  outcome: "no_automatic_action",
  classification: "new_anomaly",
  confidence: 0.9,
  reasoning: null,
  decided_by: "agent",
  ...over,
});

const work = (over: Partial<CodeWork> = {}): CodeWork =>
  ({
    incident_id: "inc1",
    work_item_id: "wi1",
    status: "RESOLVED",
    round: 1,
    max_rounds: 3,
    not_reproduced: false,
    not_reproduced_reason: null,
    mr_url: "https://github.com/rite/shop/pull/7",
    pr_url: "https://github.com/rite/shop/pull/7",
    pr_number: 7,
    approval: { approval_id: "ap1", approver: "meera@rite.digital", requester: "r@x", reason: "ok", approved_at: "2026-11-12T10:01:00Z" },
    repository: "rite/shop",
    base_branch: "main",
    open_question: null,
    end_reason: null,
    end_detail: null,
    summary: null,
    attempts: 1,
    last_error: null,
    next_attempt_at: null,
    work_item_count: 1,
    created_at: "2026-11-12T10:01:00Z",
    updated_at: "2026-11-12T10:20:00Z",
    watch: null,
    ...over,
  }) as CodeWork;

const step = (id: number, stage: string): CodeStep => ({ id, stage, round: 1, kind: "decision", input: {}, output: {}, rationale: "because", decision: `step ${id}`, at: new Date().toISOString() });

let client: QueryClient;
const page = (tab = "") => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/incident/inc1${tab ? `?tab=${tab}` : ""}`]}>
        <Routes>
          <Route path="/incident/:id" element={<IncidentPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  incident = base();
  decisions = [];
  steps = [];
  for (const m of [fetchCodeWork, fetchCodeQuestions, requestCodeFix, answerCodeQuestion, ask, toast]) m.mockReset();
  fetchCodeWork.mockResolvedValue(null);
  fetchCodeQuestions.mockResolvedValue([]);
  requestCodeFix.mockResolvedValue({});
  answerCodeQuestion.mockResolvedValue({});
});
afterEach(() => vi.useRealTimers());

describe("the title", () => {
  it("shows the title from the diagnosis, Unknown fault as a chip and the detection's own title under it", async () => {
    incident = base({ display_title: "The total drops the last item", detection_title: "Error rate 12/min on shop-totals.total, usually 2/min" });
    page();
    expect(await screen.findByRole("heading", { level: 1, name: "The total drops the last item" })).toBeTruthy();
    expect(screen.getAllByText("Unknown fault").length).toBeGreaterThan(0);
    expect(screen.queryByText("U01")).toBeNull();
    expect(screen.getByText("Detected as: Error rate 12/min on shop-totals.total, usually 2/min")).toBeTruthy();
  });

  it("shows the detection title when there is no diagnosis title yet", async () => {
    page();
    expect(await screen.findByRole("heading", { level: 1, name: "Error rate 12/min on shop-totals.total, usually 2/min" })).toBeTruthy();
    expect(screen.queryByText(/Detected as:/)).toBeNull();
  });

  it("says Known fault with its code for a catalog rule", async () => {
    incident = base({ rule_id: "F20", classification: "known_fault", title: "Duplicates by primary key on STG_ORDERS" });
    page();
    expect(await screen.findByRole("heading", { level: 1, name: "Duplicates by primary key on STG_ORDERS" })).toBeTruthy();
    expect(screen.getAllByText("Known fault F20").length).toBeGreaterThan(0);
    expect(screen.queryByText("Unknown fault")).toBeNull();
  });
});

describe("the tabs", () => {
  it("opens the tab the address names, and the others on a click, keeping the summary above them", async () => {
    page("audit");
    expect(await screen.findByText("Aegis detected the incident")).toBeTruthy();
    expect(screen.getByRole("region", { name: "Summary" })).toBeTruthy();
    expect(screen.getAllByRole("tab").map((t) => t.textContent)).toEqual(["Overview", "Evidence", "Fix", "Timeline", "Audit"]);
    expect(screen.getByRole("tab", { name: "Audit" }).getAttribute("aria-selected")).toBe("true");
    fireEvent.click(screen.getByRole("tab", { name: "Evidence" }));
    expect(await screen.findByText("No evidence lines attached.")).toBeTruthy();
    expect(screen.queryByText("Aegis detected the incident")).toBeNull();
  });

  it("starts on the Overview, with the Diagnosis and the Decision under their own names", async () => {
    page();
    expect(await screen.findByRole("heading", { name: "Diagnosis" })).toBeTruthy();
    expect(await screen.findByRole("heading", { name: "Decision" })).toBeTruthy();
    expect(await screen.findByRole("heading", { name: "Decision: what the gate said" })).toBeTruthy();
    expect(screen.queryByText(/What Aegis decided/)).toBeNull();
  });
});

describe("a code fix that ran and resolved the incident", () => {
  beforeEach(() => {
    incident = base({ status: "RESOLVED" });
    decisions = [{ id: "dec1", incident_id: "inc1", outcome: "NO_ACTION", check_no: 0, reason: "no_mapped_action", action_code: null, evaluated_at: "2026-11-12T10:00:00Z", would_be: null }];
    fetchCodeWork.mockResolvedValue(work());
  });

  it("words the decision as a code change, not as investigation only", async () => {
    page();
    expect(await screen.findByText("No automatic runbook action - a code change was needed (code fix approved by meera@rite.digital)")).toBeTruthy();
    expect(screen.queryByText(/investigation only/)).toBeNull();
  });

  it("lists the code fix under what ran, with its pull request, instead of saying nothing ran", async () => {
    page("fix");
    const heading = await screen.findByRole("heading", { name: /Fix: what ran/ });
    const panel = heading.closest("section")!;
    expect(await within(panel).findByText("Code fix")).toBeTruthy();
    expect(within(panel).getByText(/Approved by meera@rite.digital: pull request #7 opened, merged, deployed, verified\./)).toBeTruthy();
    expect(within(panel).getByRole("link", { name: "Pull request #7" }).getAttribute("href")).toBe("https://github.com/rite/shop/pull/7");
    expect(within(panel).getByText("Resolved")).toBeTruthy();
    expect(screen.queryByText("Nothing has run for this incident.")).toBeNull();
  });

  it("says the same in the summary", async () => {
    page();
    expect(await screen.findByText(/A code fix was approved by meera@rite.digital and handed to the SDLC service: pull request #7 opened, merged, deployed, verified\./)).toBeTruthy();
  });
});

describe("an incident that was logged only", () => {
  beforeEach(() => {
    incident = base({ status: "LOGGED_ONLY", logged_only_reason: "No plan: nothing in the knowledge base fits this fault." });
  });

  it("says why, in the summary", async () => {
    page();
    expect(await screen.findByText(/Why it was logged only: No plan: nothing in the knowledge base fits this fault\./)).toBeTruthy();
  });

  it("asks for a code fix anyway with the person's reason, then opens the Fix tab", async () => {
    ask.mockResolvedValue("Diagnose found it in the code");
    page();
    fireEvent.click(await screen.findByRole("button", { name: "Ask for a code fix anyway" }));
    await waitFor(() => expect(requestCodeFix).toHaveBeenCalledWith("inc1", "Diagnose found it in the code"));
    expect((ask.mock.calls[0]![0] as { title: string }).title).toBe("Ask for a code fix anyway?");
    await waitFor(() => expect(screen.getByRole("tab", { name: "Fix" }).getAttribute("aria-selected")).toBe("true"));
    expect(toast).toHaveBeenCalledWith("Asked: the code fix now waits for approval.", "ok");
  });

  it("does nothing when the dialog is cancelled", async () => {
    ask.mockResolvedValue(null);
    page();
    fireEvent.click(await screen.findByRole("button", { name: "Ask for a code fix anyway" }));
    await act(async () => undefined);
    expect(requestCodeFix).not.toHaveBeenCalled();
  });

  it("shows a refusal as an error", async () => {
    ask.mockResolvedValue("Because");
    requestCodeFix.mockRejectedValue(new Error("Incident INC-104 was not logged only"));
    page();
    fireEvent.click(await screen.findByRole("button", { name: "Ask for a code fix anyway" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Incident INC-104 was not logged only", "bad"));
  });
});

describe("a code fix while it runs", () => {
  beforeEach(() => {
    incident = base({ status: "AWAITING_CODE_FIX" });
    steps = [step(1, "planner"), step(2, "coder")];
  });

  it("shows the active agent and its latest step, and reads the work again every five seconds until it ends", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchCodeWork.mockResolvedValue(work({ status: "CODING", pr_url: null, mr_url: null, pr_number: null }));
    page("fix");
    expect(await screen.findByText("Coder is working")).toBeTruthy();
    expect(screen.getByText("Latest step:").parentElement!.textContent).toContain("step 2");
    const calls = () => fetchCodeWork.mock.calls.length;
    const before = calls();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_200);
    });
    expect(calls()).toBeGreaterThan(before);

    // Once it has ended, it is not read again.
    fetchCodeWork.mockResolvedValue(work({ status: "FAILED" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_200);
    });
    await waitFor(() => expect(screen.queryByText("Coder is working")).toBeNull());
    const after = calls();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(calls()).toBe(after);
  });

  it("puts an agent's question in a highlighted card with a reply box that answers it", async () => {
    fetchCodeWork.mockResolvedValue(
      work({ status: "NEEDS_INFO", open_question: { id: "q1", question: "Which database do the tests use?", stage: "coder", asked_at: null, reminder: false } }),
    );
    fetchCodeQuestions.mockResolvedValue([{ id: "q1", stage: "coder", round: 1, question: "Which database do the tests use?", asked_at: new Date().toISOString(), answered_at: null, answer: null, answered_by: null }]);
    page("fix");
    const card = await screen.findByRole("group", { name: "Open question" });
    expect(card.className).toContain("banner--warn");
    expect(within(card).getByText("Which database do the tests use?")).toBeTruthy();
    fireEvent.change(within(card).getByLabelText("Your answer"), { target: { value: "Postgres 16" } });
    fireEvent.click(within(card).getByRole("button", { name: /Send answer/ }));
    await waitFor(() => expect(answerCodeQuestion).toHaveBeenCalledWith("inc1", "q1", "Postgres 16"));
    // The summary names it as the one thing that needs you.
    expect(screen.getByRole("button", { name: "Answer the question" })).toBeTruthy();
  });
});
