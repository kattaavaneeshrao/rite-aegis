import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const api = vi.fn();
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => api(...a),
}));

import { EnvLogsBanner, unreachableSource, type ServiceRow } from "./LogsUnreachable";

const source = (state: string, over: Partial<ServiceRow> = {}): ServiceRow => ({
  name: "Log source (LOCAL_STACK)", kind: "log_source", state, detail: "connection refused", last_seen_at: "2026-11-12T08:00:00Z", ...over,
});

function view() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <EnvLogsBanner product="RITESYNC" env="LOCAL_STACK" />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("the unreachable-logs banner", () => {
  beforeEach(() => api.mockReset());

  it("only a down log source counts", () => {
    expect(unreachableSource([source("up")])).toBeUndefined();
    expect(unreachableSource([source("down", { kind: "component" })])).toBeUndefined();
    expect(unreachableSource([source("down")])?.detail).toBe("connection refused");
  });

  it("is a red alert naming the environment, the time and the error, linking to the Loki settings", async () => {
    api.mockResolvedValue([source("down")]);
    view();
    const alert = await screen.findByRole("alert");
    expect(alert.className).toContain("banner--bad");
    expect(alert.textContent).toContain("LOCAL_STACK is not being monitored: logs unreachable since");
    expect(alert.textContent).toContain("(connection refused)");
    expect(screen.getByRole("link").getAttribute("href")).toBe("/map?select=loki");
  });

  it("is absent while the log source is reachable", async () => {
    api.mockResolvedValue([source("up")]);
    view();
    await vi.waitFor(() => expect(api).toHaveBeenCalled());
    expect(screen.queryByRole("alert")).toBeNull();
  });
});
