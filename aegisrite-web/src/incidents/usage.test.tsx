import { render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.fn();
/* A rejection made by a spy is also reported by the spy itself as unhandled, so failures go around it. */
let failWith: Error | null = null;
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...args: unknown[]) => (failWith ? Promise.reject(failWith) : api(...args)),
}));

import { cost, MonthlyUsageCard, spent, tokens, UsageCard, type IncidentUsage } from "./usage";

const usage = (over: Partial<IncidentUsage> = {}): IncidentUsage => ({
  incident_id: "i-1",
  calls: 3,
  input_tokens: 3600,
  output_tokens: 90,
  total_ms: 4200,
  estimated_cost_usd: null,
  agents: [
    { agent_key: "planning", agent_name: "Planning agent", calls: 2, input_tokens: 2400, output_tokens: 60, total_ms: 2000, models: ["vLLM qwen3.6"], estimated_cost_usd: null },
    { agent_key: "sdlc_coder", agent_name: "SDLC Coder", calls: 1, input_tokens: null, output_tokens: null, total_ms: 2200, models: [], estimated_cost_usd: null },
  ],
  ...over,
});

const wrap = (ui: React.ReactElement) => render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{ui}</QueryClientProvider>);

beforeEach(() => {
  api.mockReset();
  failWith = null;
});

describe("usage wording", () => {
  it("formats tokens, time and cost", () => {
    expect(tokens(12345)).toBe("12,345");
    expect(tokens(null)).toBe("n/a");
    expect(spent(800)).toBe("800 ms");
    expect(spent(4200)).toBe("4.2 s");
    expect(spent(125000)).toBe("2 min 5 s");
    expect(cost(null)).toBe("n/a");
    expect(cost(1.5)).toBe("$1.50");
  });
});

describe("the Usage card", () => {
  it("lists each agent's calls, tokens, time and model, and says it is tokens only", async () => {
    api.mockResolvedValue(usage());
    wrap(<UsageCard incidentId="i-1" />);
    const card = await screen.findByRole("region", { name: "Usage" });
    expect(api).toHaveBeenCalledWith("/api/v1/incidents/i-1/usage");
    const rows = within(card).getAllByRole("row");
    expect(within(rows[1]!).getByText("2,400")).toBeTruthy();
    expect(within(rows[1]!).getByText("vLLM qwen3.6")).toBeTruthy();
    expect(within(rows[2]!).getAllByText("n/a").length).toBeGreaterThan(0);
    expect(within(card).getByText(/no cost estimate/)).toBeTruthy();
    expect(within(card).queryByText("Cost")).toBeNull();
  });

  it("shows a cost column when the service sends prices", async () => {
    api.mockResolvedValue(usage({ estimated_cost_usd: 0.42, agents: [{ ...usage().agents[0]!, estimated_cost_usd: 0.42 }] }));
    wrap(<UsageCard incidentId="i-1" />);
    const card = await screen.findByRole("region", { name: "Usage" });
    expect(within(card).getByText("Cost")).toBeTruthy();
    expect(within(card).getAllByText("$0.42").length).toBeGreaterThan(0);
  });

  it("draws nothing when there were no calls, or the service can't answer", async () => {
    api.mockResolvedValue(usage({ calls: 0, agents: [] }));
    const first = wrap(<UsageCard incidentId="i-1" />);
    await waitFor(() => expect(api).toHaveBeenCalled());
    expect(first.container.innerHTML).toBe("");
    first.unmount();
    failWith = new Error("nope");
    const second = wrap(<UsageCard incidentId="i-2" />);
    await waitFor(() => expect(second.container.innerHTML).toBe(""));
    expect(second.container.innerHTML).toBe("");
  });
});

describe("the monthly usage card", () => {
  it("lists each app's calls and tokens this month", async () => {
    api.mockResolvedValue({ month: "2026-11", apps: [{ product: "RITESYNC", calls: 12, input_tokens: 5000, output_tokens: 400 }] });
    wrap(<MonthlyUsageCard />);
    const card = await screen.findByRole("region", { name: "Model usage this month" });
    expect(within(card).getByText("RITESYNC")).toBeTruthy();
    expect(within(card).getByText("5,000")).toBeTruthy();
  });

  it("says so when there are no calls yet, and hides itself when the service errors", async () => {
    api.mockResolvedValueOnce({ month: "2026-11", apps: [] });
    const first = wrap(<MonthlyUsageCard />);
    expect(await screen.findByText(/No model calls for an app yet/)).toBeTruthy();
    first.unmount();
    failWith = new Error("nope");
    const second = wrap(<MonthlyUsageCard />);
    await waitFor(() => expect(second.container.innerHTML).toBe(""));
  });
});
