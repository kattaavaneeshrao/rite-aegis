import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { Incident } from "../api/types";

let incident: Partial<Incident>;
let timeline: unknown[]; // the events carry the code-fix types Aegis records, which IncidentEvent does not list
const fetchCodeWork = vi.fn();

vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchIncident: () => Promise.resolve(incident),
  fetchTimeline: () => Promise.resolve(timeline),
  fetchPlans: () => Promise.resolve([]),
  fetchIncidentApprovals: () => Promise.resolve([]),
  fetchDecisions: () => Promise.resolve([]),
  fetchRuns: () => Promise.resolve([]),
  fetchIncidentAudit: () => Promise.resolve([]),
  fetchSimilar: () => Promise.resolve({ incidents: [], note: null }),
  fetchSolution: () => Promise.resolve(null),
  fetchFeedback: () => Promise.resolve([]),
  fetchChat: () => Promise.resolve([]),
  fetchVerification: () => Promise.resolve(null),
  fetchResolution: () => Promise.resolve(null),
  fetchActions: () => Promise.resolve([]),
}));
vi.mock("../api/sdlc", async (original) => ({
  ...(await original<typeof import("../api/sdlc")>()),
  fetchCodeWork: (...a: unknown[]) => fetchCodeWork(...a),
  fetchCodeSteps: () => Promise.resolve([]),
  fetchCodeQuestions: () => Promise.resolve([]),
  fetchCodeDiff: () => Promise.resolve({ files: [], truncated: false }),
  fetchCodeFindings: () => Promise.resolve({ findings: [], test_files: [], test_summary: null }),
}));
vi.mock("../api/queries", async (original) => ({
  ...(await original<typeof import("../api/queries")>()),
  useKillswitch: () => ({ data: { on: false } }),
}));
vi.mock("../session", () => ({
  useSession: () => ({ user: { email: "bob@example.com" }, can: { manage: true, approve: true }, withFreshSignIn: <T,>(a: () => Promise<T>) => a() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: vi.fn(), askDetailed: vi.fn(), toast: vi.fn() }) }));

import { IncidentPage } from "./Incident";

const base = (over: Partial<Incident> = {}): Partial<Incident> => ({
  id: "inc1",
  incident_key: "INC-104",
  title: "Orders total is wrong",
  summary: "The total ignores the last item.",
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  status: "OPEN",
  priority: "HIGH",
  tier: "approve",
  rule_id: "R12",
  entity: "orders",
  detection_count: 1,
  last_seen_at: "2026-11-03T10:00:00Z",
  first_seen_at: "2026-11-03T09:00:00Z",
  duration_seconds: 60,
  diagnostic_pack: {},
  outcome: "pending",
  classification: "known_fault",
  confidence: 0.9,
  reasoning: null,
  decided_by: "agent",
  ...over,
});

const page = (tab = "") => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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
  timeline = [];
  fetchCodeWork.mockReset().mockResolvedValue(null);
});

describe("the Code section on the incident page", () => {
  it("is left out for an incident with no code-fix path", async () => {
    page();
    await screen.findByText("Orders total is wrong");
    await screen.findByText("Timeline");
    expect(screen.queryByRole("heading", { name: "Code fix" })).toBeNull();
    expect(fetchCodeWork).not.toHaveBeenCalled();
  });

  it("shows for an incident waiting for a code fix, with Approve and Reject", async () => {
    incident = base({ status: "AWAITING_CODE_FIX" });
    page("fix");
    expect(await screen.findByRole("heading", { name: "Code fix" })).toBeTruthy();
    expect(await screen.findByText("No code fix requested yet.")).toBeTruthy();
    expect(screen.getByRole("button", { name: /Approve code fix/ })).toBeTruthy();
  });

  it("shows once the timeline has code-fix events, and words them", async () => {
    incident = base({ status: "VERIFYING" });
    fetchCodeWork.mockResolvedValue({ work_item_id: "wi1", status: "MERGED", round: 2, max_rounds: 3, not_reproduced: false, mr_url: "https://github.com/rite/x/pull/7", incident_id: "i1", not_reproduced_reason: null, approval: { approval_id: "ap1", approver: "a@x", requester: "r@x", reason: "ok", approved_at: "x" }, repository: "rite/x", base_branch: "main", open_question: null, end_reason: null, end_detail: null, summary: null, attempts: 1, last_error: null, next_attempt_at: null, work_item_count: 1, created_at: "x", updated_at: new Date().toISOString() });
    timeline = [
      { seq: 1, type: "CODE_FIX_APPROVED", occurred_at: "2026-11-03T10:00:00Z", actor: "jane.doe@rite.digital", actor_type: "user", data: { reason: "Right fix" } },
      { seq: 2, type: "CODE_FIX_REWORK", occurred_at: "2026-11-03T10:30:00Z", actor: "system", actor_type: "system", data: { round: 2, cause: "ci_red" } },
      { seq: 3, type: "CODE_FIX_MERGED", occurred_at: "2026-11-03T11:00:00Z", actor: "system", actor_type: "system", data: { merged_by: "jane.doe" } },
    ];
    page("timeline");
    expect(await screen.findByText("A code fix was approved and sent to the SDLC service: Right fix")).toBeTruthy();
    expect(screen.queryByText("Back to coding, round 2: CI failed")).toBeNull(); // a detail until asked for
    fireEvent.click(screen.getByText("Show details (1)"));
    expect(screen.getByText("Back to coding, round 2: CI failed")).toBeTruthy();
    expect(screen.getByText("The merge request was merged by jane.doe; the deploy check and Post QA come next")).toBeTruthy();
    fireEvent.click(screen.getByRole("tab", { name: "Fix" }));
    expect(await screen.findByRole("link", { name: "View on GitHub" })).toBeTruthy();
    expect(screen.getByText("Round 2 of 3")).toBeTruthy();
  });

  it("says the code fix could not be read, in the section, while the rest of the page works", async () => {
    incident = base({ status: "AWAITING_CODE_FIX" });
    fetchCodeWork.mockRejectedValue(new ApiError("The SDLC service is down", "UPSTREAM", 502));
    page("fix");
    await waitFor(() => expect(screen.getByText(/The SDLC service is down/)).toBeTruthy());
    expect(screen.getByText("Orders total is wrong")).toBeTruthy();
  });
});
