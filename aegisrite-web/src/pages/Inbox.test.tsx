import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Inbox as InboxData, InboxItem } from "../api/inbox";

const fetchInbox = vi.fn();
const runInboxAction = vi.fn();
const ask = vi.fn();
const toast = vi.fn();

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...args: unknown[]) => fetchInbox(...args),
  post: (...args: unknown[]) => runInboxAction(...args),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...args: unknown[]) => ask(...args), toast }) }));
vi.mock("../console", () => ({ useScope: () => ({ product: { key: "RITESYNC", name: "RiteSync" } }) }));
vi.mock("../session", () => ({ useSession: () => ({ can: { approve: true, admin: false } }) }));
vi.mock("../api/queries", async (original) => ({
  ...(await original<typeof import("../api/queries")>()),
  usePendingApprovals: () => ({ data: [] }),
  useReviews: () => ({ data: [] }),
  usePendingFixRecords: () => ({ data: [] }),
  useOversightSummary: () => ({ data: undefined }),
}));
vi.mock("./Security", () => ({ fetchOpenFindings: () => Promise.resolve([]), findingsKey: (p: string) => ["findings", p] }));

import { Rail } from "../shell/Rail";
import { expectAccessible } from "../test/a11y";
import { Inbox } from "./Inbox";

const item = (over: Partial<InboxItem> = {}): InboxItem => ({
  id: "approval:1",
  kind: "approval",
  incident_id: "inc-1",
  incident_key: "INC-104",
  incident_title: "Loader stalled",
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  priority: "HIGH",
  since: new Date(Date.now() - 3_600_000).toISOString(),
  age_seconds: 3600,
  detail: "Approve A01 on STG_O2C_ORDERS",
  action: { label: "Review and approve", type: "navigate", target: "/incident/inc-1" },
  ...over,
});
const inbox = (items: InboxItem[]): InboxData => ({ total: items.length, counts: {}, items });

const wrap = (ui: React.ReactNode, path = "/inbox") => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/inbox" element={ui} />
        <Route path="/dashboard" element={<p>the dashboard</p>} />
        <Route path="/incident/:id" element={<p>the incident page</p>} />
      </Routes>
    </MemoryRouter>
  </QueryClientProvider>
);

beforeEach(() => {
  fetchInbox.mockReset();
  runInboxAction.mockReset();
  ask.mockReset();
  toast.mockReset();
});

describe("the inbox page", () => {
  it("says nothing needs the person, with a way to the dashboard", async () => {
    fetchInbox.mockResolvedValue(inbox([]));
    render(wrap(<Inbox />));
    expect(await screen.findByText("No actions required right now")).toBeTruthy();
    fireEvent.click(screen.getByText("Go to the dashboard"));
    expect(await screen.findByText("the dashboard")).toBeTruthy();
  });

  it("is accessible, empty and with items", async () => {
    fetchInbox.mockResolvedValue(inbox([]));
    const empty = render(wrap(<Inbox />));
    await screen.findByText("No actions required right now");
    expect(screen.getByRole("status")).toBeTruthy();
    expectAccessible(empty.container);
    empty.unmount();
    fetchInbox.mockResolvedValue(inbox([item(), item({ id: "question:1", kind: "question", action: { label: "Answer", type: "navigate", target: "/incident/inc-1" } })]));
    const full = render(wrap(<Inbox />));
    await screen.findByText("Actions to approve");
    expectAccessible(full.container);
  });

  it("groups the items by kind, in order, with their action buttons", async () => {
    fetchInbox.mockResolvedValue(
      inbox([
        item({ id: "assigned:1", kind: "assigned", action: { label: "Open incident", type: "navigate", target: "/incident/inc-1" } }),
        item({ id: "approval:1" }),
        item({ id: "question:1", kind: "question", detail: "Which schema?", action: { label: "Answer", type: "navigate", target: "/incident/inc-1" } }),
      ]),
    );
    render(wrap(<Inbox />));
    await screen.findByText("Actions to approve");
    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(headings).toEqual(["Actions to approve", "Questions from the coding agent", "Assigned to you"]);
    expect(screen.getByText("Which schema?", { exact: false })).toBeTruthy();
    expect(screen.getByText("3 waiting")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Answer" })).toBeTruthy();
  });

  it("goes to the incident with a navigate action", async () => {
    fetchInbox.mockResolvedValue(inbox([item()]));
    render(wrap(<Inbox />));
    fireEvent.click(await screen.findByRole("button", { name: "Review and approve" }));
    expect(await screen.findByText("the incident page")).toBeTruthy();
  });

  it("opens a pull request on GitHub in a new tab", async () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    fetchInbox.mockResolvedValue(
      inbox([item({ id: "pr:1", kind: "pr_review", action: { label: "Review pull request", type: "external", target: "https://github.com/rite/x/pull/4" } })]),
    );
    render(wrap(<Inbox />));
    fireEvent.click(await screen.findByRole("button", { name: "Review pull request" }));
    expect(open).toHaveBeenCalledWith("https://github.com/rite/x/pull/4", "_blank", "noopener,noreferrer");
    open.mockRestore();
  });

  it.each(["javascript:alert(document.domain)", " JavaScript:alert(1)", "data:text/html,<script>alert(1)</script>", "noop://pr/4"])(
    "never opens a link that is not a web address (%s)",
    async (target) => {
      const open = vi.spyOn(window, "open").mockReturnValue(null);
      fetchInbox.mockResolvedValue(
        inbox([item({ id: "pr:1", kind: "pr_review", action: { label: "Review pull request", type: "external", target } })]),
      );
      render(wrap(<Inbox />));
      fireEvent.click(await screen.findByRole("button", { name: "Review pull request" }));
      expect(open).not.toHaveBeenCalled();
      expect(toast).toHaveBeenCalledWith("This link is not a web address, so it was not opened.", "bad");
      open.mockRestore();
    },
  );

  const confirmable = item({
    id: "env:1",
    kind: "environment_issue",
    action: {
      label: "Confirm resolved",
      type: "api",
      method: "POST",
      target: "/api/v1/incidents/inc-1/sdlc/environment-resolved",
      body: {},
      confirm: "Confirm the environment problem is fixed?",
    },
  });

  it("does the action only after the person confirms, then reads the inbox again", async () => {
    fetchInbox.mockResolvedValue(inbox([confirmable]));
    ask.mockResolvedValue("");
    runInboxAction.mockResolvedValue({});
    render(wrap(<Inbox />));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm resolved" }));
    await waitFor(() => expect(runInboxAction).toHaveBeenCalledWith(confirmable.action.target, {}));
    expect(ask).toHaveBeenCalledWith(expect.objectContaining({ body: "Confirm the environment problem is fixed?" }));
    await waitFor(() => expect(fetchInbox).toHaveBeenCalledTimes(2));
    expect(toast).toHaveBeenCalledWith("Done.", "ok");
  });

  it("does nothing when the person cancels", async () => {
    fetchInbox.mockResolvedValue(inbox([confirmable]));
    ask.mockResolvedValue(null);
    render(wrap(<Inbox />));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm resolved" }));
    await waitFor(() => expect(ask).toHaveBeenCalled());
    expect(runInboxAction).not.toHaveBeenCalled();
  });

  it("says why when the action fails", async () => {
    fetchInbox.mockResolvedValue(inbox([confirmable]));
    ask.mockResolvedValue("");
    runInboxAction.mockRejectedValue(new Error("Not waiting on its environment"));
    render(wrap(<Inbox />));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm resolved" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Not waiting on its environment", "bad"));
  });

  it("shows a failed read plainly", async () => {
    fetchInbox.mockRejectedValue(new Error("boom"));
    render(wrap(<Inbox />));
    expect(await screen.findByText(/Couldn't load your inbox/)).toBeTruthy();
  });
});

describe("the rail's Action Required badge", () => {
  it("shows the total on the first entry and links home to the inbox", async () => {
    fetchInbox.mockResolvedValue(inbox([item(), item({ id: "approval:2" }), item({ id: "approval:3" })]));
    render(wrap(<Rail />));
    const badge = await screen.findByText("3");
    expect(badge.getAttribute("title")).toBe("Things waiting on you");
    expect(badge.closest("a")?.textContent).toContain("Action Required");
    expect(badge.closest("a")?.getAttribute("href")).toBe("/inbox");
  });

  it("has no badge when nothing waits", async () => {
    fetchInbox.mockResolvedValue(inbox([]));
    render(wrap(<Rail />));
    await waitFor(() => expect(fetchInbox).toHaveBeenCalled());
    expect(screen.getByText("Action Required").closest("a")?.querySelector(".rail__badge")).toBeNull();
  });

  it("refreshes every 30 seconds", async () => {
    const { INBOX_REFRESH_MS } = await import("../api/inbox");
    expect(INBOX_REFRESH_MS).toBe(30_000);
  });
});
