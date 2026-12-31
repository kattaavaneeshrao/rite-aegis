import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.fn();
let admin = true;

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => api(...a),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { admin } }) }));

import { AegisPlatformSection, formatAge, formatBytes, type AegisDatabase } from "./AegisPlatformSection";

const healthy: AegisDatabase = {
  status: "ok",
  reasons: ["Everything looks normal."],
  checked_at: new Date().toISOString(),
  round_trip_ms: 3.2,
  version: "PostgreSQL 16.10",
  size_bytes: 52_428_800,
  connections_used: 12,
  connections_max: 100,
  longest_query_seconds: null,
  longest_transaction_seconds: 4,
  oldest_idle_in_transaction_seconds: null,
  replicas: 0,
  schema_current: "0072_registry_soft_delete",
  schema_head: "0072_registry_soft_delete",
};

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AegisPlatformSection />
    </QueryClientProvider>,
  );
}

describe("AegisPlatformSection", () => {
  beforeEach(() => {
    api.mockReset();
    admin = true;
  });

  it("shows a healthy database in plain words with its numbers", async () => {
    api.mockResolvedValue(healthy);
    show();
    expect(await screen.findByText("Aegis's own database is working normally.")).toBeTruthy();
    expect(screen.getByText("Healthy")).toBeTruthy();
    expect(screen.getByText("12 of 100 in use")).toBeTruthy();
    expect(screen.getByText("50.0 MB")).toBeTruthy();
    expect(screen.getByText("0072_registry_soft_delete (current)")).toBeTruthy();
    expect(api).toHaveBeenCalledWith("/api/v1/platform/database");
  });

  it("lists the reasons when it needs attention", async () => {
    api.mockResolvedValue({ ...healthy, status: "warn", reasons: ["85 of 100 connections are in use: it is getting full."] });
    show();
    expect(await screen.findByText("Needs attention")).toBeTruthy();
    expect(screen.getByText("85 of 100 connections are in use: it is getting full.")).toBeTruthy();
  });

  it("shows a down database without numbers", async () => {
    api.mockResolvedValue({
      ...healthy,
      status: "down",
      reasons: ["Aegis cannot read its own database (ConnectionError)."],
      round_trip_ms: null,
      version: null,
      size_bytes: null,
      connections_used: null,
      connections_max: null,
      replicas: null,
      schema_current: null,
    });
    show();
    expect(await screen.findByText("Down")).toBeTruthy();
    expect(screen.getByText(/ConnectionError/)).toBeTruthy();
    expect(screen.queryByText("Version")).toBeNull();
  });

  it("is not shown, and asks nothing, to anyone but an Admin", () => {
    admin = false;
    show();
    expect(screen.queryByText("Aegis platform")).toBeNull();
    expect(api).not.toHaveBeenCalled();
  });

  it("formats sizes and ages", () => {
    expect(formatBytes(2048)).toBe("2 KB");
    expect(formatAge(null)).toBe("none");
    expect(formatAge(30)).toBe("30 s");
    expect(formatAge(600)).toBe("10 min");
    expect(formatAge(7200)).toBe("2.0 h");
  });
});
