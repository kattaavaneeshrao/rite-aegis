import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ChatMessage, Incident, Solution, SolutionFeedback } from "../api/types";

const fetchChat = vi.fn();
const fetchSolution = vi.fn();
vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchChat: (...args: unknown[]) => fetchChat(...args),
  fetchSolution: (...args: unknown[]) => fetchSolution(...args),
  fetchFeedback: () => Promise.resolve([]),
  fetchActions: () => Promise.resolve([]),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { manage: true, approve: true } }) }));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: vi.fn(), toast: vi.fn() }) }));

import { ChatPanel, FeedbackList, SolutionPanel, stages } from "./Incident";

const row = (over: Partial<SolutionFeedback>): SolutionFeedback => ({
  id: "f1",
  incident_id: "inc1",
  version: 1,
  verdict: "accept",
  edited_text: null,
  note: null,
  expected_plan: null,
  given_by: "alice",
  given_at: "2026-10-22T10:00:00Z",
  ...over,
});

describe("the feedback under the solution", () => {
  it("shows the text of an edit, wrapped in a quote under its line", () => {
    const long = "Re-create the index on orders.customer_id " + "x".repeat(200);
    const { container } = render(<FeedbackList items={[row({ verdict: "edit", edited_text: long })]} />);
    const li = container.querySelector("li")!;
    expect(li.textContent).toContain("alice: edit");
    const quote = li.querySelector("blockquote.quote");
    expect(quote?.textContent).toBe(long);
  });

  it("shows a note as before and adds no quote", () => {
    const { container } = render(<FeedbackList items={[row({ verdict: "reject", note: "Wrong table" })]} />);
    expect(container.querySelector("li")!.textContent).toBe("alice: reject · Wrong table");
    expect(container.querySelector("blockquote")).toBeNull();
  });

  it("shows a bare verdict as just the verdict", () => {
    render(<FeedbackList items={[row({})]} />);
    expect(screen.getByText("alice").parentElement?.textContent).toBe("alice: accept");
  });
});

const message = (seq: number, role: ChatMessage["role"], solution_version: number | null = null): ChatMessage => ({
  id: `m${seq}`,
  incident_id: "inc1",
  seq,
  role,
  text: role === "agent" ? "Done." : "Try this.",
  tool_calls: [],
  solution_version,
  given_by: "alice",
  created_at: "2026-10-22T10:00:00Z",
});

describe("the chat and the Solution card", () => {
  const SOLUTION = ["incident", "inc1", "solution"];
  const FEEDBACK = ["incident", "inc1", "feedback"];
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const incident = { id: "inc1", status: "OPEN" } as unknown as Incident;
  const shown = (version: number) => client.setQueryData(SOLUTION, { id: `s${version}`, version } as Solution);
  const invalidated = (key: string[]) => client.getQueryState(key)?.isInvalidated === true;

  beforeEach(() => {
    client.clear();
    fetchChat.mockReset();
    client.setQueryData(FEEDBACK, []);
  });

  const panel = (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ChatPanel i={incident} open />
      </MemoryRouter>
    </QueryClientProvider>
  );

  it("refreshes the solution and its feedback when the agent prepares a newer version", async () => {
    shown(1);
    fetchChat.mockResolvedValue([message(1, "person"), message(2, "agent", 1)]);
    render(panel);
    await screen.findAllByText("Done.");
    expect(invalidated(SOLUTION)).toBe(false);

    // The next answer prepares version 2; the card still shows version 1.
    await act(async () => {
      client.setQueryData(["incident", "inc1", "chat"], [message(1, "person"), message(2, "agent", 1), message(3, "person"), message(4, "agent", 2)]);
    });
    await waitFor(() => expect(invalidated(SOLUTION)).toBe(true));
    expect(invalidated(FEEDBACK)).toBe(true);
  });

  it("leaves the card alone when the chat's version is the one it shows", async () => {
    shown(2);
    fetchChat.mockResolvedValue([message(1, "person"), message(2, "agent", 2)]);
    render(panel);
    await screen.findAllByText("Done.");
    expect(invalidated(SOLUTION)).toBe(false);
  });

  it("does not poll: no further requests once the answer is in", async () => {
    shown(1);
    fetchChat.mockResolvedValue([message(1, "person"), message(2, "agent", 2)]);
    render(panel);
    await screen.findAllByText("Done.");
    expect(invalidated(SOLUTION)).toBe(true);
    expect(fetchChat.mock.calls.length).toBeLessThanOrEqual(2);
  });
});

describe("the Diagnosis panel", () => {
  const solution = (over: Partial<Solution> = {}): Solution =>
    ({
      id: "s1",
      incident_id: "inc1",
      version: 1,
      source: "agent",
      cause: "The index is missing.",
      steps: ["Rebuild it"],
      risks: [],
      confidence: 0.8,
      citations: [],
      recommended_plan: [],
      thin_evidence: false,
      note: null,
      investigation: {
        timeline: ["Errors began at 10:00"],
        likely_causes: [{ cause: "Missing index", evidence: ["1", "2"] }],
        tool_calls: [
          { tool: "probe_status", reason: "is the database up", found: "all probes answer" },
          { tool: "db_activity", reason: "any slow queries", found: "one query over 5 s" },
        ],
      },
      model: null,
      ...over,
    }) as unknown as Solution;

  const show = (s: Solution) => {
    fetchSolution.mockResolvedValue(s);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <SolutionPanel i={{ id: "inc1", product: "ritesync", status: "OPEN" } as unknown as Incident} open pending={false} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  };

  it("shows the cause, the scope, and the investigation with readable tool names", async () => {
    show(
      solution({
        scope: {
          affected_boxes: [{ box_id: "b1", name: "orders-db", kind: "database", relation: "hosts" }],
          related_incidents: [{ incident_id: "inc2", title: "Orders API slow", status: "OPEN", component: null, reason: "same box" }],
          suggested_merge: { incident_id: "inc2", reason: "Same table." },
        },
        diagnose_timed_out: true,
      }),
    );
    expect(await screen.findByText("The index is missing.")).toBeTruthy();
    expect(screen.getByText("orders-db")).toBeTruthy();
    expect(screen.getAllByRole("link", { name: "Orders API slow" }).map((a) => a.getAttribute("href"))).toEqual(["/incident/inc2", "/incident/inc2"]);
    expect(screen.getByText(/This may be the same problem as/)).toBeTruthy();
    expect(screen.getByText(/went ahead before Diagnose agent finished/)).toBeTruthy();
    expect(screen.getByText("Probe status")).toBeTruthy();
    expect(screen.getByText("Database sessions and slow queries")).toBeTruthy();
    expect(screen.queryByText("probe_status")).toBeNull();
  });

  it("works with a solution that has no scope, as today's service sends", async () => {
    show(solution());
    expect(await screen.findByText("The index is missing.")).toBeTruthy();
    expect(screen.queryByText("Affected boxes")).toBeNull();
    expect(screen.queryByText(/went ahead before/)).toBeNull();
  });
});

describe("the progress track while Verify works", () => {
  const track = (status: string, outcome = "pending") =>
    stages({ status, outcome, close_reason: null } as unknown as Incident).map((s) => `${s.l}:${s.st}`);

  it("is active at Verified while the incident is Verifying, with the earlier stages done", () => {
    expect(track("VERIFYING", "running")).toEqual(["Detection:done", "Diagnosis:done", "Decision:done", "Fix:done", "Verification:running", "Watch:pending"]);
    expect(stages({ status: "VERIFYING" } as unknown as Incident)[4]!.n).toBe("Verify is checking it held");
  });

  it("is done at Verified once the incident is resolved after a verified run", () => {
    expect(track("RESOLVED", "ran_verified")).toEqual(["Detection:done", "Diagnosis:done", "Decision:done", "Fix:done", "Verification:done", "Watch:done"]);
  });
});
