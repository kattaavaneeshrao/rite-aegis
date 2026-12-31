import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentControl, Environment, Product } from "../api/types";

const api = vi.fn();
const post = vi.fn();
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...args: unknown[]) => api(...args),
  post: (...args: unknown[]) => post(...args),
}));
vi.mock("../session", () => ({
  useSession: () => ({
    user: { email: "bob@example.com" },
    can: { manage: true, approve: true, stop: true, admin: true },
    withFreshSignIn: <T,>(action: () => Promise<T>) => action(),
  }),
}));
vi.mock("../ui/overlays", () => ({
  useOverlays: () => ({ ask: () => Promise.resolve("because"), toast: vi.fn() }),
}));

import { ENV_AGENTS, EnvAgents } from "./EnvSetup";

const PRODUCT = { id: "p1", key: "ritesync", name: "RiteSync", environments: [] } as Product;
const ENV = { key: "dev", display_order: 1, mode: "shadow" } as Environment;
const control: AgentControl = { product: "ritesync", environment: "dev", paused: false, forced_shadow: false, allow_list: [], updated_by: "", updated_at: "" };

const NAMES = ["Detect agent", "Diagnose agent", "Decision agent", "Verify agent", "Oversight agent", "Audit agent", "Assistant agent"];

const renderAgents = () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <EnvAgents p={PRODUCT} e={ENV} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  api.mockReset().mockResolvedValue([control]);
  post.mockReset().mockResolvedValue({});
});

describe("the agents listed in an environment's setup", () => {
  it("has all seven agents, in flow order, with their new keys and names", () => {
    expect(ENV_AGENTS.map(([key, name]) => [key, name])).toEqual([
      ["detect", "Detect agent"],
      ["diagnose", "Diagnose agent"],
      ["planning", "Decision agent"],
      ["verify", "Verify agent"],
      ["oversight", "Oversight agent"],
      ["audit", "Audit agent"],
      ["assistant", "Assistant agent"],
    ]);
  });

  it("shows one row per agent under its new name and reads each one's controls by its new key", async () => {
    renderAgents();
    const rows = await screen.findAllByRole("row");
    expect(rows.map((r) => within(r).getByText(/ agent$/).textContent)).toEqual(NAMES);
    await waitFor(() => expect(api).toHaveBeenCalledTimes(7));
    expect(api.mock.calls.map((c) => c[0]).sort()).toEqual(
      ["detect", "diagnose", "planning", "verify", "oversight", "audit", "assistant"].map((k) => `/api/v1/agents/${k}/controls`).sort(),
    );
  });

  it("pauses an agent here through its new key", async () => {
    renderAgents();
    const row = (await screen.findByText("Decision agent")).closest("tr")!;
    await waitFor(() => expect((within(row).getByRole("button", { name: "Pause here" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(within(row).getByRole("button", { name: "Pause here" }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith("/api/v1/agents/planning:pause", { product: "ritesync", environment: "dev", reason: "because" }),
    );
  });
});
