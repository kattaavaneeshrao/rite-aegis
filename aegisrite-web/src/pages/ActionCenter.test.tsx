import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.fn();
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => api(...a),
}));
vi.mock("../console", () => ({
  useHere: () => ({ product: { key: "RITESYNC" }, env: { key: "LOCAL_STACK" } }),
}));

import { ActionCenter } from "./ActionCenter";
import { expectAccessible } from "../test/a11y";

const row = (over: Record<string, unknown>) => ({
  id: "i1", incident_key: "INC-1", rule_id: "F01", product: "RITESYNC", environment: "LOCAL_STACK", entity: "T", title: "An incident",
  priority: "HIGH", tier: "approve", status: "RESOLVED", outcome: "would_run", duration_seconds: 60, first_seen_at: "2026-11-01T10:00:00Z",
  needs_review: false, classification: null, ...over,
});

function view(url: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/action/:tab?" element={<ActionCenter />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("the Watching state filter", () => {
  beforeEach(() => {
    api.mockReset();
    api.mockImplementation((path: string) => {
      if (path.startsWith("/api/v1/incidents") && path.includes("state=watching"))
        return Promise.resolve([
          row({ id: "w", title: "Watched fix", watch_status: "watching", watch_until: new Date(Date.now() + (4 * 24 + 3) * 3_600_000 + 60_000).toISOString() }),
          row({ id: "b", title: "Fix that failed", status: "AWAITING_APPROVAL", watch_status: "reopened", watch_until: new Date(Date.now() + 3_600_000).toISOString() }),
        ]);
      return Promise.resolve([]);
    });
  });

  it("offers Watching and asks the list for it", async () => {
    view("/action/incidents?state=watching");
    expect(screen.getByRole("option", { name: "Watching" })).toBeTruthy();
    expect(await screen.findByText("Watched fix")).toBeTruthy();
    expect(api.mock.calls.some(([p]) => String(p).includes("state=watching"))).toBe(true);
  });

  it("shows the countdown on a watching incident and 'came back' on a reopened one", async () => {
    view("/action/incidents?state=watching");
    expect(await screen.findByText(/watching · 4d 3h left/)).toBeTruthy();
    expect(screen.getByText("came back")).toBeTruthy();
  });
});

describe("repeated incidents and storms", () => {
  const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
  beforeEach(() => {
    api.mockReset();
    api.mockImplementation((path: string) => {
      if (path.startsWith("/api/v1/incidents") && path.includes("state=open"))
        return Promise.resolve([
          row({
            id: "s", title: "Anomaly storm", rule_id: "U02", entity: "RITESYNC", status: "OPEN", last_seen_at: ago(2), occurrences: 14, detection_count: 14,
            occurrence_series: [0, 0, 1, 4, 9],
            affected_components: ["map-ctl", "map-ui"],
            members: [
              { id: "m1", rule_id: "U01", entity: "map-ctl", title: "Odd map-ctl", status: "OPEN", priority: "MEDIUM", detection_count: 3, first_seen_at: ago(30), last_seen_at: ago(5) },
              { id: "m2", rule_id: "U01", entity: "map-ui", title: "Odd map-ui", status: "OPEN", priority: "MEDIUM", detection_count: 1, first_seen_at: ago(20), last_seen_at: ago(20) },
            ],
          }),
          row({ id: "o", title: "Lone fault", status: "OPEN", last_seen_at: ago(47), occurrences: 1, detection_count: 1, occurrence_series: [0, 1] }),
        ]);
      return Promise.resolve([]);
    });
  });

  it("asks for storms folded, shows seen counts and a sparkline per row", async () => {
    view("/action/incidents");
    expect(await screen.findByText("seen 14× · last 2m ago")).toBeTruthy();
    expect(screen.getByText("seen once · 47m ago")).toBeTruthy();
    expect(document.querySelectorAll("svg.spark").length).toBe(2);
    expect(api.mock.calls.some(([p]) => String(p).includes("group=storm"))).toBe(true);
    expect(screen.queryByText("Odd map-ctl")).toBeNull();
  });

  it("expands a storm row to its member incidents", async () => {
    view("/action/incidents");
    fireEvent.click(await screen.findByRole("button", { name: /Show 2 folded incidents · 2 components/ }));
    expect(screen.getByText("Odd map-ctl")).toBeTruthy();
    expect(screen.getByText("Odd map-ui")).toBeTruthy();
    expect(screen.getByText("seen 3× · last 5m ago")).toBeTruthy();
  });

  it("lists everything flat when grouping is turned off", async () => {
    view("/action/incidents?group=0");
    await screen.findByText("Lone fault");
    expect(api.mock.calls.every(([p]) => !String(p).includes("group=storm"))).toBe(true);
  });
});

describe("accessibility of the incidents list", () => {
  it("has named controls and header cells, with a list and with none", async () => {
    api.mockReset();
    api.mockImplementation((path: string) => Promise.resolve(path.startsWith("/api/v1/incidents") ? [row({ id: "a", title: "One" }), row({ id: "b", title: "Two", priority: "CRITICAL", status: "FAILED" })] : []));
    const full = view("/action/incidents");
    await screen.findByText("One");
    expectAccessible(full.container);
    full.unmount();
    api.mockReset();
    api.mockResolvedValue([]);
    const none = view("/action/incidents");
    expect(await screen.findByText("No incidents match.")).toBeTruthy();
    expect(screen.getByRole("link", { name: "Check System Health" }).getAttribute("href")).toBe("/health");
    expectAccessible(none.container);
  });
});
