import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.fn();
let failWith: Error | null = null;

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => (failWith ? Promise.reject(failWith) : api(...a)),
}));
vi.mock("../console", () => ({
  useHere: () => ({ product: { key: "RITESYNC" }, env: { key: "LOCAL_STACK" } }),
}));

import { ProbesSection, type ProbeCheck } from "./ProbesSection";

const base: ProbeCheck = {
  id: "web",
  name: "Web app",
  kind: "frontend",
  address: "https://app.example.com/home",
  status: "up",
  checked_at: new Date(Date.now() - 120_000).toISOString(),
  response_ms: 42,
  detail: "HTTP 200",
  failures: 0,
  failures_before_incident: 3,
  interval_seconds: 60,
  incident_id: null,
};

function section() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <MemoryRouter>
      <QueryClientProvider client={client}>
        <ProbesSection />
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

describe("ProbesSection", () => {
  beforeEach(() => {
    api.mockReset();
    failWith = null;
  });

  it("shows a healthy probe with its address, speed and age", async () => {
    api.mockResolvedValue([base]);
    section();
    expect(await screen.findByText("Web app")).toBeTruthy();
    expect(screen.getByText("Frontend")).toBeTruthy();
    expect(screen.getByText("Healthy")).toBeTruthy();
    expect(screen.getByText("https://app.example.com/home")).toBeTruthy();
    expect(screen.getByText("answered in 42 ms")).toBeTruthy();
    expect(screen.getByText(/Checked 2m ago/)).toBeTruthy();
    expect(api).toHaveBeenCalledWith("/api/v1/health/probes?product=RITESYNC&environment=LOCAL_STACK");
  });

  it("shows a down probe with its failures and the incident link", async () => {
    api.mockResolvedValue([{ ...base, status: "down", failures: 2, response_ms: 42, detail: "Connection refused", incident_id: "inc-1" }]);
    section();
    expect(await screen.findByText("Down")).toBeTruthy();
    expect(screen.getByText("no answer 2 of 3 times")).toBeTruthy();
    expect(screen.getByText("Connection refused")).toBeTruthy();
    expect(screen.getByRole("link", { name: /incident/i }).getAttribute("href")).toBe("/incident/inc-1");
  });

  it("shows a probe never run as not checked", async () => {
    api.mockResolvedValue([{ ...base, status: "not_checked", checked_at: null, response_ms: null, detail: null }]);
    section();
    expect(await screen.findByText("Not checked yet", { selector: ".db-card__status" })).toBeTruthy();
    expect(screen.queryByText(/answered in/)).toBeNull();
  });

  it("says how to add one when the map has none, with a link to the map", async () => {
    api.mockResolvedValue([]);
    section();
    expect(await screen.findByText(/Not monitored: no component has a probe address/)).toBeTruthy();
    expect(screen.getByRole("link", { name: /System Map/ }).getAttribute("href")).toBe("/map");
  });

  it("says when the probes can't be read", async () => {
    failWith = new Error("boom");
    section();
    await waitFor(() => expect(screen.getByText(/probes/i)).toBeTruthy());
  });
});
