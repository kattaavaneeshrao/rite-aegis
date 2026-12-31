import { act, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { Verification, VerificationCheck } from "../api/types";

const fetchVerification = vi.fn();
/* A rejection made by a spy is also reported by the spy itself as unhandled, so failures go around it. */
let failWith: Error | null = null;
vi.mock("../api/incidents", () => ({ fetchVerification: (...args: unknown[]) => (failWith ? Promise.reject(failWith) : fetchVerification(...args)) }));

import { VerifyPanel, VerifyPanelView } from "./verify";

const NOW = new Date("2026-10-30T10:00:00Z");
const iso = (secondsFromNow: number) => new Date(NOW.getTime() + secondsFromNow * 1000).toISOString();

const check = (over: Partial<VerificationCheck> = {}): VerificationCheck => ({
  name: "Rule F01 stayed quiet",
  kind: "rule_quiet",
  status: "ok",
  detail: "No new detections for orders in 10 minutes",
  ...over,
});

const verification = (over: Partial<Verification> = {}): Verification => ({
  state: "checking",
  attempt: 1,
  window_seconds: 600,
  started_at: iso(-200),
  ends_at: iso(400),
  finished_at: null,
  checks: [
    check(),
    check({ name: "orders-app answers its probe", kind: "probe", status: "pending", detail: "Waiting for the next probe" }),
    check({ name: "Database sessions", kind: "database", status: "not_applicable", detail: "No database on this box" }),
  ],
  next: null,
  ...over,
});

const view = (v: Verification) => render(<VerifyPanelView v={v} />);

describe("the Verify panel", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date", "setInterval", "clearInterval", "setTimeout", "clearTimeout"] });
    vi.setSystemTime(NOW);
  });
  afterEach(() => vi.useRealTimers());

  it("shows a check in progress with the attempt, the window and a countdown that ticks", () => {
    view(verification());
    expect(screen.getByText("Checking")).toBeTruthy();
    expect(screen.getByText("Attempt 1 of 2")).toBeTruthy();
    expect(screen.getByText(/A 10-minute window/)).toBeTruthy();
    expect(screen.getByText("6m 40s left")).toBeTruthy();
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("33");
    expect(screen.getByText("The result is known when the window ends.")).toBeTruthy();
    act(() => {
      vi.advanceTimersByTime(40_000);
    });
    expect(screen.getByText("6m 00s left")).toBeTruthy();
  });

  it("lists each check with its status and detail", () => {
    view(verification());
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows).toHaveLength(3);
    expect(within(rows[0]!).getByText("Rule F01 stayed quiet")).toBeTruthy();
    expect(within(rows[0]!).getByText("Passed")).toBeTruthy();
    expect(within(rows[0]!).getByText("No new detections for orders in 10 minutes")).toBeTruthy();
    expect(within(rows[1]!).getByText("Waiting")).toBeTruthy();
    expect(within(rows[2]!).getByText("Not applicable")).toBeTruthy();
  });

  it("says it is finishing when the window has ended but the result is not in", () => {
    view(verification({ ends_at: iso(-5) }));
    expect(screen.getByText("Finishing the last check…")).toBeTruthy();
  });

  it("says a check that has not started yet is waiting for the product", () => {
    view(verification({ state: "pending", started_at: null, ends_at: null, checks: [] }));
    expect(screen.getByText("Waiting to start")).toBeTruthy();
    expect(screen.getByText(/it starts once the product reports the action done/)).toBeTruthy();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText("No checks yet.")).toBeTruthy();
  });

  it("shows a verified fix, with no countdown and what happens next", () => {
    view(verification({ state: "verified", finished_at: iso(-30), next: "resolved" }));
    expect(screen.getByText("Verified")).toBeTruthy();
    expect(screen.getByText("The fix held.")).toBeTruthy();
    expect(screen.queryByText(/ left$/)).toBeNull();
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText(/The incident is resolved\. A fix record is drafted/)).toBeTruthy();
  });

  it("shows a failed first attempt, with the failed check and that Diagnose runs again", () => {
    view(
      verification({
        state: "failed",
        finished_at: iso(-30),
        next: "retry_diagnose",
        checks: [check({ status: "failed", detail: "The rule fired again 4 minutes in" })],
      }),
    );
    expect(screen.getByText("The rule fired again 4 minutes in")).toBeTruthy();
    const note = screen.getByText("The fault is still there.").closest(".banner")!;
    expect(note.textContent).toContain("Diagnose agent runs again");
    expect(note.textContent).toContain("attempt 2 of 2");
    expect(note.className).toContain("banner--warn");
  });

  it("marks the second attempt, and says a person needs to decide when Verify gave up", () => {
    view(verification({ state: "failed", attempt: 2, finished_at: iso(-30), next: "waiting_for_people", checks: [check({ status: "failed", detail: "Still firing" })] }));
    expect(screen.getByText("Attempt 2 of 2")).toBeTruthy();
    expect(screen.getByText(/This is the last check/)).toBeTruthy();
    const note = screen.getByText("The fault is still there.").closest(".banner")!;
    expect(note.textContent).toContain("Verify agent gave up after two attempts. A person needs to decide");
    expect(note.className).toContain("banner--bad");
  });
});

describe("Verify's panel on an incident", () => {
  const mount = (open = true) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <VerifyPanel id="inc1" open={open} />
      </QueryClientProvider>,
    );
  };
  beforeEach(() => {
    failWith = null;
    fetchVerification.mockReset();
  });

  it("shows nothing when Verify never ran", async () => {
    fetchVerification.mockResolvedValue(null);
    const { container } = mount();
    await waitFor(() => expect(fetchVerification).toHaveBeenCalledWith("inc1"));
    expect(container.textContent).toBe("");
  });

  it("shows the panel once the service answers", async () => {
    fetchVerification.mockResolvedValue(verification({ state: "verified", finished_at: iso(-30), next: "resolved" }));
    mount(false);
    expect(await screen.findByText("The fix held.")).toBeTruthy();
  });

  it("shows a failure to read it, not a blank", async () => {
    failWith = new ApiError("Boom", "INTERNAL", 500);
    mount();
    expect(await screen.findByText(/Boom/)).toBeTruthy();
  });
});

describe("polling while Verify works", () => {
  beforeEach(() => {
    failWith = null;
    fetchVerification.mockReset();
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval", "setTimeout", "clearTimeout"] });
  });
  afterEach(() => vi.useRealTimers());

  const mount = (open: boolean) =>
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <VerifyPanel id="inc1" open={open} />
      </QueryClientProvider>,
    );
  const settle = () => act(async () => void (await vi.advanceTimersByTimeAsync(0)));
  const tick = () => act(async () => void (await vi.advanceTimersByTimeAsync(10_000)));

  it("reads again every 10 s while checking, and stops once it has finished", async () => {
    fetchVerification.mockResolvedValue(verification({ ends_at: new Date(Date.now() + 600_000).toISOString() }));
    mount(true);
    await settle();
    expect(fetchVerification).toHaveBeenCalledTimes(1);
    await tick();
    expect(fetchVerification).toHaveBeenCalledTimes(2);
    fetchVerification.mockResolvedValue(verification({ state: "verified", next: "resolved", finished_at: new Date().toISOString() }));
    await tick();
    expect(fetchVerification).toHaveBeenCalledTimes(3);
    await tick();
    await tick();
    expect(fetchVerification).toHaveBeenCalledTimes(3);
  });

  it("keeps looking for an open incident Verify has not reached, but not for a closed one", async () => {
    fetchVerification.mockResolvedValue(null);
    const open = mount(true);
    await settle();
    await tick();
    expect(fetchVerification).toHaveBeenCalledTimes(2);
    open.unmount();
    fetchVerification.mockClear();
    mount(false);
    await settle();
    await tick();
    expect(fetchVerification).toHaveBeenCalledTimes(1);
  });
});
