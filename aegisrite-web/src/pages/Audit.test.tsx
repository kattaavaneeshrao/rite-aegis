import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { AuditReport, AuditReportDetail } from "../api/types";

const fetchAuditBlocks = vi.fn();
const fetchAuditReports = vi.fn();
const fetchAuditReport = vi.fn();
const runAuditReview = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let can = { approve: true, admin: true };

vi.mock("../api/incidents", async (original) => ({
  ...(await original<typeof import("../api/incidents")>()),
  fetchAuditBlocks: (...args: unknown[]) => fetchAuditBlocks(...args),
}));
vi.mock("../api/oversight", async (original) => ({
  ...(await original<typeof import("../api/oversight")>()),
  fetchAuditReports: (...args: unknown[]) => fetchAuditReports(...args),
  fetchAuditReport: (...args: unknown[]) => fetchAuditReport(...args),
  runAuditReview: (...args: unknown[]) => runAuditReview(...args),
}));
vi.mock("../session", () => ({
  useSession: () => ({ can, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...args: unknown[]) => ask(...args), toast }) }));

import { Audit } from "./Audit";

const INC = "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23";
const SUMMARY = "Plans were mostly sound; two fit scores looked high.";
const report = (over: Partial<AuditReport> = {}): AuditReport => ({
  id: "rep1",
  period_start: "2026-10-19T00:00:00Z",
  period_end: "2026-10-26T00:00:00Z",
  created_at: new Date(Date.now() - 3_600_000).toISOString(),
  sample_size: 12,
  findings_count: 2,
  summary: SUMMARY,
  status: "complete",
  ...over,
});
const detail = (over: Partial<AuditReportDetail> = {}): AuditReportDetail => ({
  ...report(),
  findings: [
    { severity: "serious", title: "Fit score too high", detail: "The plan scored 0.9 and failed.", incident_ids: [INC], audit_block_ids: ["abcdef1234567890"] },
    { severity: "info", title: "Detect dismissals look right", detail: "No missed incident.", incident_ids: [], audit_block_ids: [] },
  ],
  sample: [{ incident_id: INC, incident_ref: "INC-104", outcome: "Resolved", note: "Verify agreed" }],
  ...over,
});

function page(path = "/audit") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="audit" element={<Audit />} />
          <Route path="audit/:tab" element={<Audit />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  for (const m of [fetchAuditBlocks, fetchAuditReports, fetchAuditReport, runAuditReview, ask]) m.mockReset();
  toast.mockClear();
  can = { approve: true, admin: true };
  fetchAuditBlocks.mockResolvedValue([]);
  fetchAuditReports.mockResolvedValue([report()]);
  fetchAuditReport.mockResolvedValue(detail());
  runAuditReview.mockResolvedValue({ started: true, workflow_id: "wf1" });
});

describe("the Audit tabs", () => {
  it("opens on the ledger and keeps its verify button", async () => {
    page();
    expect(screen.getByRole("button", { name: "Ledger" }).className).toContain("is-on");
    expect(screen.getByRole("button", { name: /Verify the chain/ })).toBeTruthy();
    await waitFor(() => expect(fetchAuditBlocks).toHaveBeenCalled());
    expect(fetchAuditReports).not.toHaveBeenCalled();
  });

  it("switches to the interval reviews and lists the reports", async () => {
    page();
    fireEvent.click(screen.getByRole("button", { name: "Interval reviews" }));
    expect(await screen.findByText(SUMMARY)).toBeTruthy();
    expect(fetchAuditReports).toHaveBeenCalledWith(20);
    const row = screen.getByText(SUMMARY).closest("tr")!;
    expect(within(row).getByText("12")).toBeTruthy();
    expect(within(row).getByText("2")).toBeTruthy();
    expect(screen.queryByRole("button", { name: /Verify the chain/ })).toBeNull();
  });

  it("opens straight on the interval reviews from its address", async () => {
    page("/audit/reviews");
    expect(await screen.findByText(SUMMARY)).toBeTruthy();
  });

  it("marks a partial report", async () => {
    fetchAuditReports.mockResolvedValue([report({ status: "partial" })]);
    page("/audit/reviews");
    expect(await screen.findByText("partial")).toBeTruthy();
  });

  it("says when no review has run", async () => {
    fetchAuditReports.mockResolvedValue([]);
    page("/audit/reviews");
    expect(await screen.findByText("No interval review yet.")).toBeTruthy();
  });

  it("shows a failure to read the reports", async () => {
    fetchAuditReports.mockRejectedValue(new ApiError("Boom", "INTERNAL", 500));
    page("/audit/reviews");
    expect(await screen.findByText(/Boom/)).toBeTruthy();
  });

  it("asks for more when a full page came back", async () => {
    fetchAuditReports.mockResolvedValue(Array.from({ length: 20 }, (_, n) => report({ id: `rep${n}` })));
    page("/audit/reviews");
    await screen.findAllByText("Open");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    });
    await waitFor(() => expect(fetchAuditReports).toHaveBeenLastCalledWith(40));
  });
});

describe("a report", () => {
  const open = async () => {
    page("/audit/reviews");
    await screen.findByText(SUMMARY);
    fireEvent.click(screen.getByRole("button", { name: "Open" }));
  };

  it("shows its summary, findings with severity and incident links, and the sample table", async () => {
    await open();
    expect(await screen.findByText("Fit score too high")).toBeTruthy();
    expect(fetchAuditReport).toHaveBeenCalledWith("rep1");
    expect(screen.getByText("Serious")).toBeTruthy();
    expect(screen.getByText("Info")).toBeTruthy();
    expect(screen.getByText("The plan scored 0.9 and failed.")).toBeTruthy();
    expect(screen.getByText("block abcdef12")).toBeTruthy();
    expect(screen.getByText(/12 incidents sampled/)).toBeTruthy();
    const links = screen.getAllByRole("link", { name: "INC-104" });
    expect(links).toHaveLength(2);
    expect(links[0]!.getAttribute("href")).toBe(`/incident/${INC}`);
    const table = screen.getByRole("table");
    expect(within(table).getByText("Resolved")).toBeTruthy();
    expect(within(table).getByText("Verify agreed")).toBeTruthy();
  });

  it("goes back to the list", async () => {
    await open();
    await screen.findByText("Fit score too high");
    fireEvent.click(screen.getByRole("button", { name: /All interval reviews/ }));
    expect(await screen.findByRole("button", { name: "Open" })).toBeTruthy();
  });

  it("says when a report is partial or found nothing", async () => {
    fetchAuditReport.mockResolvedValue(detail({ status: "partial", findings: [], sample: [], sample_size: 0, findings_count: 0 }));
    await open();
    expect(await screen.findByText("The review found nothing to flag.")).toBeTruthy();
    expect(screen.getByText(/did not finish everything/)).toBeTruthy();
    expect(screen.getByText("No incident was sampled.")).toBeTruthy();
  });

  it("shows a failure to read the report", async () => {
    fetchAuditReport.mockRejectedValue(new ApiError("Gone", "NOT_FOUND", 404));
    await open();
    expect(await screen.findByText(/Gone/)).toBeTruthy();
  });
});

describe("running a review now", () => {
  const run = async () => {
    page("/audit/reviews");
    await screen.findByText(SUMMARY);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Run a review now/ }));
    });
  };

  it("asks for a reason, starts it, and reads the reports again", async () => {
    ask.mockResolvedValue("Checking after the release");
    await run();
    expect(ask.mock.calls[0]![0]).toMatchObject({ title: "Run an interval review now?", reason: "Reason" });
    expect(runAuditReview).toHaveBeenCalledWith("Checking after the release");
    expect(toast).toHaveBeenCalledWith("Started: the report appears here when it is done.", "ok");
    await waitFor(() => expect(fetchAuditReports.mock.calls.length).toBeGreaterThan(1));
  });

  it("does nothing when the dialog is cancelled", async () => {
    ask.mockResolvedValue(null);
    await run();
    expect(runAuditReview).not.toHaveBeenCalled();
  });

  it("shows ALREADY_RUNNING as information", async () => {
    ask.mockResolvedValue("Again");
    runAuditReview.mockRejectedValue(new ApiError("Running", "ALREADY_RUNNING", 409));
    await run();
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith("A review is already running; its report appears here when it is done.", "info");
  });

  it("shows any other failure as an error", async () => {
    ask.mockResolvedValue("Again");
    runAuditReview.mockRejectedValue(new ApiError("No.", "FORBIDDEN", 403));
    await run();
    expect(toast).toHaveBeenCalledWith("No.", "bad");
  });

  it("is offered to Admins only", async () => {
    can = { approve: true, admin: false };
    page("/audit/reviews");
    await screen.findByText(SUMMARY);
    expect(screen.queryByRole("button", { name: /Run a review now/ })).toBeNull();
  });
});
