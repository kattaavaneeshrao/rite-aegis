import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeStep, Incident } from "../api/types";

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

import { expectAccessible } from "../test/a11y";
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

describe("the incident page is accessible", () => {
  it("names its tabs and controls on the Overview, Evidence and Fix tabs", async () => {
    const overview = page();
    await screen.findByRole("heading", { name: "Diagnosis" });
    expect(screen.getByRole("tablist")).toBeTruthy();
    expectAccessible(overview.container);
    overview.unmount();
    for (const tab of ["evidence", "fix"]) {
      const v = page(tab);
      await screen.findByRole("tab", { name: tab === "fix" ? "Fix" : "Evidence" });
      await new Promise((r) => setTimeout(r, 50));
      expectAccessible(v.container);
      v.unmount();
    }
  });

  it("explains an empty Similar incidents panel, with a link to backfill for an Admin only", async () => {
    page("evidence");
    expect(await screen.findByText("No similar incidents")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Backfill the knowledge base" })).toBeNull();
  });
});
