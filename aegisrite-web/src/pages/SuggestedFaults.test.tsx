import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { FaultSuggestion } from "../api/catalog";

const fetchFaultSuggestions = vi.fn();
const decideFaultSuggestion = vi.fn();
const markFaultSuggestionAdopted = vi.fn();
const saveRule = vi.fn();
const ask = vi.fn();
const toast = vi.fn();

vi.mock("../api/catalog", async (original) => ({
  ...(await original<typeof import("../api/catalog")>()),
  fetchFaultSuggestions: (...args: unknown[]) => fetchFaultSuggestions(...args),
  decideFaultSuggestion: (...args: unknown[]) => decideFaultSuggestion(...args),
  markFaultSuggestionAdopted: (...args: unknown[]) => markFaultSuggestionAdopted(...args),
  saveRule: (...args: unknown[]) => saveRule(...args),
}));
vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchActions: () => Promise.resolve([{ code: "A01", name: "Re-queue a table" }]),
}));
vi.mock("../console", () => ({ useHere: () => ({ product: { key: "RITESYNC", name: "RiteSync" }, env: { key: "LOCAL_STACK" } }) }));
vi.mock("../session", () => ({
  useSession: () => ({ can: { approve: true, admin: true }, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...args: unknown[]) => ask(...args), toast }) }));

import { SuggestedFaults } from "./SuggestedFaults";

const REGEX = "(?i)Login\\s+failed\\s+for\\s+user\\s+.*?\\s+on\\s+(?P<entity_id>[A-Za-z0-9_.$#-]+)";

const suggestion = (over: Partial<FaultSuggestion> = {}): FaultSuggestion => ({
  id: "fs1",
  incident_id: "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23",
  incident_ref: "INC-U01-104",
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  source: "fix_record",
  code: "F38",
  draft: {
    name: "The loader's service account was locked",
    component: "ritesync-loader",
    signature: "The loader's service account was locked after a password change.",
    default_tier: "approve",
    default_priority: "HIGH",
    action_plan: [{ code: "A01", parameters: { table: "{entity}" } }],
    detection: { enabled: true, grouping_window_seconds: 900, entity: "entity_id", match: { level: ["error"], message_regex: REGEX, component: ["ritesync-loader"] } },
  },
  cause: "The loader's service account was locked after a password change.",
  resolution: "Ran: re-queue STG_O2C_ORDERS. The product reported success and Verify's checks passed.",
  sample_lines: ["Login failed for user 'svc_loader' on STG_O2C_ORDERS"],
  drafted_at: new Date(Date.now() - 600_000).toISOString(),
  status: "pending",
  decided_by: null,
  decided_at: null,
  decision_reason: null,
  rule_code: null,
  adopted_at: null,
  ...over,
});

function page() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <SuggestedFaults />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  // jsdom has no scrolling; the rule form scrolls itself into view when it opens.
  Element.prototype.scrollIntoView = vi.fn();
  for (const m of [fetchFaultSuggestions, decideFaultSuggestion, markFaultSuggestionAdopted, saveRule, ask, toast]) m.mockReset();
  fetchFaultSuggestions.mockResolvedValue([suggestion()]);
  decideFaultSuggestion.mockResolvedValue(suggestion({ status: "approved", decided_by: "admin@aegis.test", decided_at: new Date().toISOString() }));
  saveRule.mockResolvedValue({ rule: { code: "F38" }, knowledge: "1 fault document sent to the knowledge base" });
  markFaultSuggestionAdopted.mockResolvedValue(suggestion({ status: "adopted", rule_code: "F38" }));
});

describe("the Suggested faults tab", () => {
  it("shows what was drafted from the fixed unknown fault", async () => {
    page();
    expect(await screen.findByText("The loader's service account was locked")).toBeTruthy();
    expect(screen.getByText("F38")).toBeTruthy();
    expect(screen.getByText("INC-U01-104")).toBeTruthy();
    expect(screen.getByText(REGEX)).toBeTruthy();
    expect(screen.getByText("A01 table={entity}")).toBeTruthy();
    expect(fetchFaultSuggestions).toHaveBeenCalledWith("RITESYNC", "pending");
  });

  it("asks for a reason, approves, then opens the rule form filled in; saving it records the rule", async () => {
    ask.mockResolvedValueOnce("Recurs on every password rotation").mockResolvedValueOnce("Known fault from INC-U01-104");
    page();
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    await waitFor(() => expect(decideFaultSuggestion).toHaveBeenCalledWith("fs1", true, "Recurs on every password rotation"));
    expect(await screen.findByRole("heading", { name: "New known fault from INC-U01-104" })).toBeTruthy();
    expect((screen.getByDisplayValue("F38") as HTMLInputElement).value).toBe("F38");
    expect(screen.getByDisplayValue("The loader's service account was locked")).toBeTruthy();
    expect(screen.getByDisplayValue("ritesync-loader")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Save/ }));
    await waitFor(() => expect(saveRule).toHaveBeenCalled());
    const [product, code, body] = saveRule.mock.calls[0] as [string, string, Record<string, unknown>];
    expect([product, code]).toEqual(["RITESYNC", "F38"]);
    expect(body.default_tier).toBe("approve");
    expect(body.action_plan).toEqual([{ code: "A01", parameters: { table: "{entity}" } }]);
    expect((body.detection as { match: { message_regex: string } }).match.message_regex).toBe(REGEX);
    await waitFor(() => expect(markFaultSuggestionAdopted).toHaveBeenCalledWith("fs1", "F38"));
  });

  it("rejects with a reason and opens no form", async () => {
    ask.mockResolvedValueOnce("Only happened once");
    page();
    fireEvent.click(await screen.findByRole("button", { name: /Reject/ }));
    await waitFor(() => expect(decideFaultSuggestion).toHaveBeenCalledWith("fs1", false, "Only happened once"));
    expect(screen.queryByRole("heading", { name: /New known fault/ })).toBeNull();
  });

  it("does nothing when the reason is cancelled", async () => {
    ask.mockResolvedValueOnce(null);
    page();
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    await waitFor(() => expect(ask).toHaveBeenCalled());
    expect(decideFaultSuggestion).not.toHaveBeenCalled();
  });
});
