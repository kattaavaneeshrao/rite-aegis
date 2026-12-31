import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const apiMaybe = vi.fn();
const api = vi.fn();
const post = vi.fn();
const toast = vi.fn();
let manage = true;

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  apiMaybe: (...a: unknown[]) => apiMaybe(...a),
  api: (...a: unknown[]) => api(...a),
  post: (...a: unknown[]) => post(...a),
}));
vi.mock("../console", () => ({
  useHere: () => ({ product: { key: "RITESYNC" }, env: { key: "LOCAL_STACK" } }),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { manage, approve: true, stop: true, admin: manage } }) }));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: vi.fn(), toast }) }));
vi.mock("../api/maps", () => ({ fetchMap: vi.fn() }));

import { CommentaryTab, MAX_RANGE_LINES, StreamTab } from "./Health";
import { expectAccessible } from "../test/a11y";

const written = (at: string, text: string) => ({ status: "written", text, highlights: [], model: "qwen3.6", reason: null, created_at: at });

function view() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CommentaryTab />
    </QueryClientProvider>,
  );
}

describe("the commentary's Refresh button", () => {
  beforeEach(() => {
    apiMaybe.mockReset();
    post.mockReset();
    toast.mockReset();
    manage = true;
  });

  it("asks for a new commentary and shows it once a newer one is written", async () => {
    apiMaybe
      .mockResolvedValueOnce(written("2026-10-22T10:00:00Z", "The old commentary."))
      .mockResolvedValueOnce(written("2026-10-22T10:00:00Z", "The old commentary."))
      .mockResolvedValue(written("2026-10-22T10:05:00Z", "The new commentary."));
    post.mockResolvedValue({ already_running: false, previous_at: "2026-10-22T10:00:00Z" });
    view();
    expect(await screen.findByText("The old commentary.")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: /Refresh/ }));
    expect(post).toHaveBeenCalledWith("/api/v1/health/commentary:refresh?product=RITESYNC&environment=LOCAL_STACK");
    expect(await screen.findByRole("button", { name: /Refreshing/ })).toHaveProperty("disabled", true);
    expect(await screen.findByText("The new commentary.", {}, { timeout: 6000 })).toBeTruthy();
    expect(toast).toHaveBeenCalledWith("Commentary refreshed.", "ok");
    expect(screen.getByRole("button", { name: /Refresh/ })).toHaveProperty("disabled", false);
  });

  it("is off for someone who cannot manage, and says who can", async () => {
    manage = false;
    apiMaybe.mockResolvedValue(written("2026-10-22T10:00:00Z", "The old commentary."));
    view();
    const button = await screen.findByRole("button", { name: /Refresh/ });
    expect(button).toHaveProperty("disabled", true);
    expect(button.getAttribute("title")).toMatch(/Admins and Operators/);
    expect(post).not.toHaveBeenCalled();
  });

  it("offers the same button before any commentary exists", async () => {
    apiMaybe.mockResolvedValue(null);
    view();
    expect(await screen.findByText("No commentary yet.")).toBeTruthy();
    await waitFor(() => expect(screen.getByRole("button", { name: /Refresh/ })).toBeTruthy());
  });
});

describe("the Health commentary is accessible", () => {
  it("has named controls, and says what to do when there is none", async () => {
    apiMaybe.mockResolvedValue(written("2026-10-22T10:00:00Z", "The commentary."));
    const { container, unmount } = view();
    await screen.findByText("The commentary.");
    expectAccessible(container);
    unmount();
    apiMaybe.mockResolvedValue(null);
    const none = view();
    await screen.findByText("No commentary yet.");
    expect(screen.getByRole("status")).toBeTruthy();
    expectAccessible(none.container);
  });
});

const line = (id: string, time: string, text: string) => ({ id, time, level: "info", component: "api", entity: null, request_id: null, text });
const page = (lines: ReturnType<typeof line>[], older: string | null = null, total: number | null = null) => ({ lines, next_after_id: null, older_before_id: older, total, kept_hours: 96 });

function stream() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <StreamTab />
    </QueryClientProvider>,
  );
}

describe("the log stream's time range, Run query and Live", () => {
  beforeEach(() => api.mockReset());
  const url = (call: number) => new URL(String(api.mock.calls[call]?.[0]), "http://x");

  it("follows new lines by default, with Live on", async () => {
    api.mockResolvedValue(page([line("01A", "2026-11-20T10:00:00Z", "live line")]));
    stream();
    expect(await screen.findByText("live line")).toBeTruthy();
    expect(url(0).searchParams.get("since")).toBeNull();
    expect(screen.getByRole("button", { name: /Live/ }).getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByText(/Aegis keeps the last 4 days of lines/)).toBeTruthy();
  });

  it("offers Grafana's quick ranges up to the 4 days Aegis keeps, and reads one at once", async () => {
    api.mockResolvedValue(page([]));
    stream();
    await waitFor(() => expect(api).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: /Last 1 hour/ }));
    const dialog = screen.getByRole("dialog", { name: "Time range" });
    const quick = [...dialog.querySelectorAll("li button")].map((b) => b.textContent);
    expect(quick).toEqual(["Last 5 minutes", "Last 15 minutes", "Last 30 minutes", "Last 1 hour", "Last 3 hours", "Last 6 hours", "Last 12 hours", "Last 24 hours", "Last 2 days", "Last 4 days"]);

    api.mockReset();
    api.mockResolvedValue(page([line("01B", "2026-11-20T09:00:00Z", "range line")]));
    const before = Date.now();
    fireEvent.click(screen.getByRole("button", { name: "Last 24 hours" }));
    expect(await screen.findByText("range line")).toBeTruthy();
    const since = Date.parse(url(0).searchParams.get("since")!);
    const until = Date.parse(url(0).searchParams.get("until")!);
    expect(until - since).toBe(24 * 3600_000);
    expect(until).toBeGreaterThanOrEqual(before);
    expect(screen.getByRole("button", { name: /Live/ }).getAttribute("aria-pressed")).toBe("false");
    expect(screen.getByRole("button", { name: /Last 24 hours/ })).toBeTruthy();
  });

  it("reads an absolute From and To, in the display time zone", async () => {
    api.mockResolvedValue(page([]));
    stream();
    await waitFor(() => expect(api).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: /Last 1 hour/ }));
    const [from, to] = screen.getByRole("dialog", { name: "Time range" }).querySelectorAll("input.mono");
    fireEvent.change(from!, { target: { value: "2026-11-19 09:30" } });
    fireEvent.change(to!, { target: { value: "2026-11-20 10:00:15" } });
    api.mockReset();
    api.mockResolvedValue(page([]));
    fireEvent.click(screen.getByRole("button", { name: "Apply time range" }));
    await waitFor(() => expect(api).toHaveBeenCalled());
    expect(url(0).searchParams.get("since")).toBe("2026-11-19T09:30:00.000Z");
    expect(url(0).searchParams.get("until")).toBe("2026-11-20T10:00:15.000Z");
    expect(screen.getByRole("button", { name: /2026-11-19 09:30 to 2026-11-20 10:00:15/ })).toBeTruthy();
    expect(await screen.findByText("No lines in this time range.")).toBeTruthy();
  });

  it("says what is wrong with a range it cannot read, and reads nothing", async () => {
    api.mockResolvedValue(page([]));
    stream();
    await waitFor(() => expect(api).toHaveBeenCalled());
    fireEvent.click(screen.getByRole("button", { name: /Last 1 hour/ }));
    const [from, to] = screen.getByRole("dialog", { name: "Time range" }).querySelectorAll("input.mono");
    fireEvent.change(from!, { target: { value: "now" } });
    fireEvent.change(to!, { target: { value: "now-1h" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply time range" }));
    expect(screen.getByText("From must be before To.")).toBeTruthy();
    fireEvent.change(from!, { target: { value: "yesterday" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply time range" }));
    expect(screen.getByText(/"yesterday" is not a time/)).toBeTruthy();
  });

  it("Run query reads the range again up to now, and pages to older lines", async () => {
    api.mockResolvedValue(page([]));
    stream();
    await waitFor(() => expect(api).toHaveBeenCalled());
    api.mockReset();
    api
      .mockResolvedValueOnce(page([line("01B", "2026-11-20T09:00:00Z", "newer line")], "01B", 2))
      .mockResolvedValueOnce(page([line("01A", "2026-11-20T08:00:00Z", "older line")]));
    fireEvent.click(screen.getByRole("button", { name: /Run query/ }));
    expect(await screen.findByText("newer line")).toBeTruthy();
    expect(Date.parse(url(0).searchParams.get("until")!) - Date.parse(url(0).searchParams.get("since")!)).toBe(3600_000);

    expect(screen.getByText(/1 of 2 lines in this range, newest first/)).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Load older" }));
    expect(await screen.findByText("older line")).toBeTruthy();
    expect(url(1).searchParams.get("before_id")).toBe("01B");
    expect(url(1).searchParams.get("since")).toBe(url(0).searchParams.get("since"));
    expect(screen.getByText(/All 2 lines in this range/)).toBeTruthy();
  });

  it("Live stops and starts following without losing what is on screen", async () => {
    api.mockResolvedValue(page([line("01A", "2026-11-20T10:00:00Z", "kept line")]));
    stream();
    expect(await screen.findByText("kept line")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: /Live/ }));
    expect(screen.getByRole("button", { name: /Live/ }).getAttribute("aria-pressed")).toBe("false");
    expect(screen.getByText("kept line")).toBeTruthy();
    const calls = api.mock.calls.length;
    fireEvent.click(screen.getByRole("button", { name: /Live/ }));
    await waitFor(() => expect(api.mock.calls.length).toBeGreaterThan(calls));
    expect(url(api.mock.calls.length - 1).searchParams.get("since")).toBeNull();
  });

  it("stops paging at the most one view shows, and says to narrow the range", async () => {
    api.mockResolvedValue(page([]));
    stream();
    await waitFor(() => expect(api).toHaveBeenCalled());
    const many = Array.from({ length: MAX_RANGE_LINES }, (_, i) => line(`01${String(i).padStart(6, "0")}`, "2026-11-20T09:00:00Z", `line ${i}`));
    api.mockReset();
    api.mockResolvedValue(page(many, "01000000", 6030));
    fireEvent.click(screen.getByRole("button", { name: /Run query/ }));
    expect(await screen.findByText(/narrow the time range or add a filter/, {}, { timeout: 20_000 })).toBeTruthy();
    expect(screen.getByText(/5,000 of 6,030 lines in this range/)).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Load older" })).toBeNull();
  }, 30_000);
});
