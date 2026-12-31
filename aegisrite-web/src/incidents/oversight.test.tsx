import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { OversightReview } from "../api/types";

const fetchOversightReviews = vi.fn();
vi.mock("../api/oversight", async (original) => ({
  ...(await original<typeof import("../api/oversight")>()),
  fetchOversightReviews: (...args: unknown[]) => fetchOversightReviews(...args),
}));

import { OversightLine } from "./oversight";

const review = (over: Partial<OversightReview> = {}): OversightReview => ({
  id: "r1",
  reviewed_at: "2026-10-30T10:00:00Z",
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  incident_id: "inc1",
  incident_ref: "INC-104",
  agent: "diagnose",
  decision_kind: "diagnosis",
  decision_summary: "Blamed the loader queue",
  audit_block_id: null,
  verdict: "ok",
  reason: "Matches the evidence.",
  model: null,
  human_verdict: null,
  human_by: null,
  human_at: null,
  human_note: null,
  ...over,
});

const show = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <OversightLine incidentId="inc1" />
      </MemoryRouter>
    </QueryClientProvider>,
  );

beforeEach(() => {
  fetchOversightReviews.mockReset();
});

describe("the Oversight line on an incident", () => {
  it("lists the reviews of this incident's decisions with verdict chips, the worst first", async () => {
    fetchOversightReviews.mockResolvedValue([
      review(),
      review({ id: "r2", verdict: "serious", agent: "gate", decision_kind: "gate", decision_summary: "Ran the restart unattended", reason: "Nobody approved it." }),
    ]);
    const { container } = show();
    expect(await screen.findByText("Oversight")).toBeTruthy();
    expect(fetchOversightReviews).toHaveBeenCalledWith({ incident_id: "inc1", limit: 50 });
    expect(screen.getByText("reviewed 2 decisions")).toBeTruthy();
    const items = [...container.querySelectorAll("li")];
    expect(items[0]!.textContent).toContain("Serious");
    expect(items[0]!.textContent).toContain("Decision gate gate decision: Ran the restart unattended");
    expect(items[0]!.textContent).toContain("Nobody approved it.");
    expect(items[1]!.textContent).toContain("OK");
    expect(items[1]!.textContent).toContain("Diagnose agent diagnosis: Blamed the loader queue");
    expect(items[1]!.textContent).not.toContain("Matches the evidence.");
    expect(screen.getByRole("link", { name: "All reviews" }).getAttribute("href")).toBe("/oversight");
  });

  it("says when a person has marked a review", async () => {
    fetchOversightReviews.mockResolvedValue([review({ human_verdict: "agreed" })]);
    show();
    expect(await screen.findByText(/a person agreed/)).toBeTruthy();
  });

  it("draws nothing when there are no reviews", async () => {
    fetchOversightReviews.mockResolvedValue([]);
    const { container } = show();
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalled());
    expect(container.textContent).toBe("");
  });

  it("draws nothing when the reviews cannot be read", async () => {
    fetchOversightReviews.mockImplementation(() => Promise.reject(new ApiError("Forbidden", "FORBIDDEN", 403)));
    const { container } = show();
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalled());
    await act(async () => {
      await new Promise((r) => setTimeout(r, 20));
    });
    expect(container.textContent).toBe("");
  });
});
