import { render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const fetchFixRecords = vi.fn();
const fetchOversightSummary = vi.fn();
let can = { approve: true, admin: true };

vi.mock("../api/catalog", async (original) => ({
  ...(await original<typeof import("../api/catalog")>()),
  fetchFixRecords: (...args: unknown[]) => fetchFixRecords(...args),
}));
vi.mock("../api/oversight", async (original) => ({
  ...(await original<typeof import("../api/oversight")>()),
  fetchOversightSummary: (...args: unknown[]) => fetchOversightSummary(...args),
}));
vi.mock("../api/queries", async (original) => ({
  ...(await original<typeof import("../api/queries")>()),
  usePendingApprovals: () => ({ data: [] }),
  useReviews: () => ({ data: [] }),
}));
vi.mock("../pages/Security", () => ({ fetchOpenFindings: () => Promise.resolve([]), findingsKey: (p: string) => ["findings", p] }));
const RITESYNC = { product: { key: "RITESYNC", name: "RiteSync" }, loading: false, error: null };
let scope: { product: { key: string; name: string } | null; loading: boolean; error: unknown } = RITESYNC;
vi.mock("../console", () => ({ useScope: () => scope }));
vi.mock("../session", () => ({ useSession: () => ({ can }) }));

import { usePendingFixRecords } from "../api/queries";
import { Rail } from "./Rail";

const wrap = (ui: React.ReactNode) => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter>{ui}</MemoryRouter>
  </QueryClientProvider>
);

beforeEach(() => {
  fetchFixRecords.mockReset();
  fetchOversightSummary.mockReset();
  fetchOversightSummary.mockResolvedValue({ unreviewed_serious: 0 });
  can = { approve: true, admin: true };
  scope = RITESYNC;
});

describe("the rail before any application is registered", () => {
  const OPERATE_AND_REVIEW = [
    "Action Required", "Dashboard", "Incidents & Approvals", "System Map", "System Health", "Shift Reports",
    "Detect Review", "Oversight", "Security",
  ]; // prettier-ignore

  it("greys out Operate and Review: shown, but not links", () => {
    scope = { product: null, loading: false, error: null };
    render(wrap(<Rail />));
    for (const label of OPERATE_AND_REVIEW) {
      const item = screen.getByText(label).closest(".rail__item");
      expect(item?.tagName, label).toBe("SPAN");
      expect(item?.getAttribute("aria-disabled"), label).toBe("true");
      expect(item?.getAttribute("title"), label).toContain("register an application first");
    }
    // where an Admin registers one stays a link
    expect(screen.getByText("Applications & Environments").closest("a")?.getAttribute("href")).toBe("/apps");
  });

  it("does not grey anything out while the applications are still loading", () => {
    scope = { product: null, loading: true, error: null };
    render(wrap(<Rail />));
    expect(screen.getByText("Dashboard").closest("a")).not.toBeNull();
  });

  it("makes them links again once there is an application", () => {
    render(wrap(<Rail />));
    for (const label of OPERATE_AND_REVIEW) {
      expect(screen.getByText(label).closest("a"), label).not.toBeNull();
    }
  });
});

describe("the count of pending fix records", () => {
  it("shows on the Catalog entry in the rail", async () => {
    fetchFixRecords.mockResolvedValue([{ id: "a" }, { id: "b" }, { id: "c" }]);
    render(wrap(<Rail />));
    const badge = await screen.findByText("3");
    expect(badge.getAttribute("title")).toBe("Fix records waiting for a decision");
    expect(badge.closest("a")?.textContent).toContain("Catalog");
    expect(fetchFixRecords).toHaveBeenCalledWith({ status: "pending", product: "RITESYNC", limit: 200 });
  });

  it("shows no badge when none are waiting", async () => {
    fetchFixRecords.mockResolvedValue([]);
    render(wrap(<Rail />));
    await waitFor(() => expect(fetchFixRecords).toHaveBeenCalled());
    expect(screen.getByText("Catalog").closest("a")?.querySelector(".rail__badge")).toBeNull();
  });

  it("is not read for someone who can neither approve nor administer", () => {
    can = { approve: false, admin: false };
    render(wrap(<Rail />));
    expect(fetchFixRecords).not.toHaveBeenCalled();
  });

  it("is shared: the hook reads once a minute, and only the pending ones", async () => {
    fetchFixRecords.mockResolvedValue([{ id: "a" }]);
    let seen: unknown;
    function Probe() {
      const q = usePendingFixRecords("RITESYNC");
      seen = q.data;
      return null;
    }
    render(wrap(<Probe />));
    await waitFor(() => expect(seen).toEqual([{ id: "a" }]));
    expect(fetchFixRecords).toHaveBeenCalledWith({ status: "pending", product: "RITESYNC", limit: 200 });
  });
});

describe("the count of serious reviews nobody has marked", () => {
  it("shows on the Oversight entry in the rail", async () => {
    fetchFixRecords.mockResolvedValue([]);
    fetchOversightSummary.mockResolvedValue({ unreviewed_serious: 2 });
    render(wrap(<Rail />));
    const badge = await screen.findByText("2");
    expect(badge.getAttribute("title")).toBe("Serious reviews nobody has marked yet");
    expect(badge.closest("a")?.textContent).toContain("Oversight");
    expect(fetchOversightSummary).toHaveBeenCalledWith("RITESYNC");
  });

  it("shows no badge when there are none", async () => {
    fetchFixRecords.mockResolvedValue([]);
    render(wrap(<Rail />));
    await waitFor(() => expect(fetchOversightSummary).toHaveBeenCalled());
    expect(screen.getByText("Oversight").closest("a")?.querySelector(".rail__badge")).toBeNull();
  });

  it("is not read for someone who can neither approve nor administer, though the entry stays", () => {
    can = { approve: false, admin: false };
    render(wrap(<Rail />));
    expect(fetchOversightSummary).not.toHaveBeenCalled();
    expect(screen.getByText("Oversight")).toBeTruthy();
  });
});
