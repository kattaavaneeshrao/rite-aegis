import { render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import type { Incident, IncidentEvent, IncidentListItem } from "../api/types";

const DOWN = {
  id: "inc1",
  incident_key: "INC-U01-202611130900-ABC123",
  rule_id: "U01",
  product: "RITESYNC",
  environment: "PROD",
  entity: "map-bidrite-postgres",
  title: "BidRite Postgres (agents) is down",
  summary: "BidRite Postgres (agents) (database, db.example:5432) stopped answering at 09:00 UTC: connection refused",
  priority: "HIGH",
  tier: "investigate",
  status: "OPEN",
  outcome: "no_automatic_action",
  close_reason: null,
  diagnostic_pack: { probe: { kind: "component_down", component: "map/map-bidrite-postgres", name: "BidRite Postgres (agents)" } },
  detection_count: 1,
  first_seen_at: "2026-11-13T09:00:00Z",
  last_seen_at: "2026-11-13T09:00:00Z",
  closed_at: null,
  duration_seconds: 60,
  created_at: "2026-11-13T09:00:00Z",
  updated_at: "2026-11-13T09:00:00Z",
  classification: "new_anomaly",
  confidence: null,
  reasoning: null,
  decided_by: "fallback",
  needs_review: false,
} as unknown as IncidentListItem;

vi.mock("../console", () => ({ useHere: () => ({ product: { key: "RITESYNC" }, env: { key: "PROD" } }) }));
vi.mock("../api/queries", async (original) => ({
  ...(await original<typeof import("../api/queries")>()),
  useIncidents: () => ({ data: [DOWN], isLoading: false, isError: false }),
  usePendingApprovals: () => ({ data: [], isLoading: false, isError: false }),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { manage: true, approve: true, stop: true, admin: true } }) }));
vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchIncident: async () => DOWN,
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: vi.fn(), toast: vi.fn() }) }));

import { ActionCenter } from "../pages/ActionCenter";
import { IncidentPage } from "../pages/Incident";
import { classificationChip, componentDown, entityLabel, outcomeLabel, timelineSentence } from "./wording";

function view() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/action/incidents"]}>
        <Routes>
          <Route path="/action/:tab" element={<ActionCenter />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("an incident for a component that stopped answering", () => {
  it("reads as an Unknown fault titled by the component's name, never its internal id, in the list row", () => {
    const { container } = view();
    expect(screen.getByText("BidRite Postgres (agents) is down")).toBeTruthy();
    expect(screen.getByText("Unknown fault")).toBeTruthy();
    expect(container.textContent).not.toMatch(/anomaly|unclassified/i);
    expect(screen.getByText("No automatic action - a person needs to look")).toBeTruthy();
    expect(container.querySelector("tbody")?.textContent).toContain("Open");
    expect(container.textContent).not.toContain("map-bidrite-postgres");
    expect(container.textContent).not.toContain("Logged only");
  });

  it("shows the same in the incident page's header", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/incident/inc1"]}>
          <Routes>
            <Route path="/incident/:id" element={<IncidentPage />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect((await screen.findByRole("heading", { level: 1 })).textContent).toBe("BidRite Postgres (agents) is down");
    expect(screen.getAllByText("Unknown fault").length).toBeGreaterThan(0);
    expect(container.querySelector("section.panel")?.textContent).not.toContain("map-bidrite-postgres");
    expect(container.querySelector("section.panel")?.textContent).not.toMatch(/anomaly/i);
  });

  it("is told apart from every other incident, which reads as before", () => {
    const other = { ...DOWN, diagnostic_pack: {}, outcome: "no_automatic_action" } as unknown as Incident;
    expect(componentDown(DOWN as unknown as Incident)?.name).toBe("BidRite Postgres (agents)");
    expect(componentDown(other)).toBeNull();
    expect(entityLabel(other)).toBe("map-bidrite-postgres");
    expect(classificationChip(other)).toBe("Unknown fault");
    expect(classificationChip({ ...other, rule_id: "F20", classification: "known_fault" })).toBe("Known fault");
    expect(outcomeLabel(other)).toBe("No automatic action");
  });

  it("words its timeline: down, still down, answering again", () => {
    const ev = (type: string, data: Record<string, unknown>) => ({ type, data }) as unknown as IncidentEvent;
    expect(timelineSentence(ev("DETECTED", { component_down: "Web app", summary: "Web app stopped answering" }))).toBe(
      "Web app is down: Web app stopped answering",
    );
    expect(timelineSentence(ev("DETECTION_GROUPED", { component_down: "Web app" }))).toContain("Web app still isn't answering");
    expect(
      timelineSentence(ev("CLOSED", { recovered: true, reason: "Web app answers again (down for 4m 12s)", close_reason: "fault_cleared" })),
    ).toBe("Web app answers again (down for 4m 12s)");
    expect(timelineSentence(ev("DECISION_RECORDED", { component_down: true, outcome: "NO_ACTION", action_code: null, check: 0 }))).toBe(
      "No automatic action - a person needs to look",
    );
  });
});
