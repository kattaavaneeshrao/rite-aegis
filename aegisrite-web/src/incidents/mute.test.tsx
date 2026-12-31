/* Muting a noisy error pattern: from a Suspected new-error incident, and from System Health, Log patterns. */

import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Incident } from "../api/types";

const toast = vi.fn();
const ask = vi.fn();
const muteIncidentErrors = vi.fn();
const api = vi.fn();
const post = vi.fn();
let manage = true;

vi.mock("../api/incidents", () => ({
  decide: vi.fn(),
  fetchActions: () => Promise.resolve([]),
  confirmIncident: vi.fn(),
  dismissIncident: vi.fn(),
  muteIncidentErrors: (...args: unknown[]) => muteIncidentErrors(...args),
}));
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...a: unknown[]) => api(...a),
  post: (...a: unknown[]) => post(...a),
}));
vi.mock("../console", () => ({ useHere: () => ({ product: { key: "WEBAPP" }, env: { key: "DEV" } }) }));
vi.mock("../session", () => ({
  useSession: () => ({ user: { email: "bob@example.com" }, can: { manage, approve: true, stop: true, admin: false } }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...a: unknown[]) => ask(...a), toast }) }));
vi.mock("../api/maps", () => ({ fetchMap: vi.fn() }));

import { SuspectedPanel } from "./parts";
import { PatternsTab } from "../pages/Health";

const incident = (rule_id: string) => ({ id: "inc1", incident_key: "INC-U01-1", rule_id, confidence: 0.4, environment: "DEV" }) as unknown as Incident;

function show(node: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  toast.mockReset();
  ask.mockReset();
  muteIncidentErrors.mockReset();
  api.mockReset();
  post.mockReset();
  manage = true;
});

describe("a Suspected incident raised by a new error pattern", () => {
  it("mutes its error and dismisses it, with the reason given", async () => {
    ask.mockResolvedValue("Logged on every deploy");
    muteIncidentErrors.mockResolvedValue({ incident_id: "inc1", patterns: [{ component: "web", template_id: "a", template: "x" }], dismissed: true });
    show(<SuspectedPanel i={incident("U01")} showIncident={false} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Mute this error/ }));
    });
    expect(muteIncidentErrors).toHaveBeenCalledWith("inc1", "Logged on every deploy");
    expect(toast).toHaveBeenCalledWith("Muted 1 error pattern and dismissed.", "ok");
  });

  it("sends nothing when the dialog is cancelled", async () => {
    ask.mockResolvedValue(null);
    show(<SuspectedPanel i={incident("U01")} showIncident={false} />);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Mute this error/ }));
    });
    expect(muteIncidentErrors).not.toHaveBeenCalled();
  });

  it("isn't offered on an incident raised by a known fault", () => {
    show(<SuspectedPanel i={incident("F01")} showIncident={false} />);
    expect(screen.queryByRole("button", { name: /Mute this error/ })).toBeNull();
    expect(screen.getByRole("button", { name: /Dismiss/ })).toBeTruthy();
  });
});

describe("Log patterns", () => {
  const pattern = (muted: boolean) => ({
    template_id: "abcdef0123456789",
    component: "web",
    template: "GET /api/orders/<NUM> 404",
    status: "NEW",
    last_hour: 3,
    last_24h: 40,
    normal_24h: null,
    muted,
  });

  it("mutes a pattern with a reason and marks the muted ones", async () => {
    api.mockResolvedValue([pattern(false)]);
    ask.mockResolvedValue("Bots probing old links");
    post.mockResolvedValue({ muted: true });
    show(<PatternsTab />);
    const button = await screen.findByRole("button", { name: "Mute" });
    await act(async () => {
      fireEvent.click(button);
    });
    expect(post).toHaveBeenCalledWith("/api/v1/health/patterns:mute", {
      product: "WEBAPP",
      environment: "DEV",
      component: "web",
      template_id: "abcdef0123456789",
      reason: "Bots probing old links",
    });
    expect(toast).toHaveBeenCalledWith("Muted: it won't open incidents.", "ok");
  });

  it("offers Unmute on a muted pattern", async () => {
    api.mockResolvedValue([pattern(true)]);
    show(<PatternsTab />);
    expect(await screen.findByRole("button", { name: "Unmute" })).toBeTruthy();
    expect(screen.getByText("muted")).toBeTruthy();
  });

  it("offers no button to someone who cannot manage", async () => {
    manage = false;
    api.mockResolvedValue([pattern(false)]);
    show(<PatternsTab />);
    expect(await screen.findByText("GET /api/orders/<NUM> 404")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Mute" })).toBeNull();
  });
});
