import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { describe, it, vi } from "vitest";
import { expectAccessible } from "../test/a11y";

vi.mock("../api/maps", async (original) => ({
  ...(await original<typeof import("../api/maps")>()),
  fetchMap: () =>
    Promise.resolve({
      product: "RITESYNC", environment: "LOCAL_STACK", version: 1, saved_by: "a@x.com", saved_at: "2026-11-12T10:00:00Z", reason: "first",
      components: [{ id: "c1", type: "loki", name: "Loki", x: 100, y: 100, values: {}, secrets: {}, status: "connected", reasons: [], incident_ids: [] }],
      links: [], readiness: [], unmapped_log_components: [], draft: null,
    }),
  fetchTypes: () =>
    Promise.resolve({
      types: [{ key: "loki", name: "Loki", group: "needed", shape: "system", description: "Logs", fields: [], need: "log", testable: true, connect: [], singleton: true }],
      needs: [],
    }),
}));
vi.mock("../api/queries", async (original) => ({ ...(await original<typeof import("../api/queries")>()), useIncidents: () => ({ data: [] }) }));
vi.mock("../console", () => ({ useHere: () => ({ product: { key: "RITESYNC", name: "RiteSync", environments: [{ key: "LOCAL_STACK" }] }, env: { key: "LOCAL_STACK" } }) }));
vi.mock("../session", () => ({ useSession: () => ({ can: { admin: false, manage: false }, withFreshSignIn: <T,>(a: () => Promise<T>) => a() }) }));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: vi.fn(), toast: vi.fn() }) }));
vi.mock("../ask/context", () => ({ useMapSetup: () => undefined }));

import { SystemMap } from "./SystemMap";

describe("the System Map page", () => {
  it("is accessible and shows the map's components by name", async () => {
    const { container } = render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <SystemMap />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await screen.findAllByText(/Loki/);
    expectAccessible(container);
  });
});
