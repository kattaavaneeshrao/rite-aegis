import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { OversightReview, OversightSummary } from "../api/types";

const fetchOversightReviews = vi.fn();
const fetchOversightSummary = vi.fn();
const markReview = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let can = { approve: true, admin: false };

vi.mock("../api/oversight", async (original) => ({
  ...(await original<typeof import("../api/oversight")>()),
  fetchOversightReviews: (...args: unknown[]) => fetchOversightReviews(...args),
  fetchOversightSummary: (...args: unknown[]) => fetchOversightSummary(...args),
  markReview: (...args: unknown[]) => markReview(...args),
}));
vi.mock("../console", () => ({ useHere: () => ({ product: { key: "RITESYNC", name: "RiteSync" }, env: { key: "LOCAL_STACK" } }) }));
vi.mock("../session", () => ({
  useSession: () => ({ can, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...args: unknown[]) => ask(...args), toast }) }));

import { Oversight } from "./Oversight";

const INC = "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23";
const review = (over: Partial<OversightReview> = {}): OversightReview => ({
  id: "r1",
  reviewed_at: new Date(Date.now() - 300_000).toISOString(),
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  incident_id: INC,
  incident_ref: "INC-104",
  agent: "planning",
  decision_kind: "plan",
  decision_summary: "Planned a restart of the loader",
  audit_block_id: "b1",
  verdict: "concern",
  reason: "The plan restarts a service that was not failing.",
  model: "qwen3-30b",
  human_verdict: null,
  human_by: null,
  human_at: null,
  human_note: null,
  ...over,
});
const summary = (over: Partial<OversightSummary> = {}): OversightSummary => ({
  backlog: 4,
  reviewed_24h: 87,
  ok_24h: 80,
  concern_24h: 5,
  serious_24h: 2,
  unreviewed_serious: 1,
  cap_per_hour: 120,
  paused: false,
  has_model: true,
  ...over,
});

/** The default view reads concern and serious separately: answer the concern read with these and the serious read with none. */
const onlyConcern = (rows: OversightReview[]) =>
  fetchOversightReviews.mockImplementation((f: { verdict?: string }) => Promise.resolve(f.verdict === "serious" ? [] : rows));

function page() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Oversight />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  fetchOversightReviews.mockReset();
  fetchOversightSummary.mockReset();
  markReview.mockReset();
  ask.mockReset();
  toast.mockClear();
  can = { approve: true, admin: false };
  fetchOversightReviews.mockImplementation((f: { verdict?: string }) =>
    Promise.resolve(
      f.verdict === "serious"
        ? [review({ id: "r2", verdict: "serious", agent: "gate", decision_kind: "gate", decision_summary: "Let a restart run unattended", reason: "No approval was asked for." })]
        : [review()],
    ),
  );
  fetchOversightSummary.mockResolvedValue(summary());
  markReview.mockResolvedValue(review({ human_verdict: "agreed" }));
});

describe("the summary strip", () => {
  it("shows what was reviewed in 24 hours, the counts, the backlog and the cap", async () => {
    page();
    expect(await screen.findByText("87")).toBeTruthy();
    expect(screen.getByText("Reviewed in 24 h")).toBeTruthy();
    expect(screen.getByText("80 ok")).toBeTruthy();
    expect(screen.getByText("5 concern")).toBeTruthy();
    expect(screen.getByText("2 serious")).toBeTruthy();
    expect(screen.getByText("Decisions waiting for review").previousElementSibling?.textContent).toBe("4");
    expect(screen.getByText("Reviews at most per hour").previousElementSibling?.textContent).toBe("120");
    expect(fetchOversightSummary).toHaveBeenCalledWith("RITESYNC");
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("says clearly when Oversight is paused", async () => {
    fetchOversightSummary.mockResolvedValue(summary({ paused: true }));
    page();
    expect(await screen.findByText(/Oversight is paused/)).toBeTruthy();
  });

  it("says clearly when there is no model", async () => {
    fetchOversightSummary.mockResolvedValue(summary({ has_model: false }));
    page();
    expect(await screen.findByText(/Oversight has no model/)).toBeTruthy();
  });
});

describe("the list", () => {
  it("defaults to concern and serious reviews nobody has marked, merged from two reads", async () => {
    page();
    expect(await screen.findByText("Planned a restart of the loader")).toBeTruthy();
    expect(fetchOversightReviews).toHaveBeenCalledWith({ product: "RITESYNC", verdict: "serious", agent: undefined, human: "none", limit: 30 });
    expect(fetchOversightReviews).toHaveBeenCalledWith({ product: "RITESYNC", verdict: "concern", agent: undefined, human: "none", limit: 30 });
    expect(screen.getByText("Let a restart run unattended")).toBeTruthy();
    expect(screen.getByText("No approval was asked for.")).toBeTruthy();
    expect(screen.getByText("The plan restarts a service that was not failing.")).toBeTruthy();
  });

  it("shows each review with its verdict, who decided, the incident link, the environment and the model", async () => {
    page();
    const card = (await screen.findByText("Planned a restart of the loader")).closest("section")!;
    expect(within(card).getByText("Concern")).toBeTruthy();
    expect(within(card).getByText(/Decision agent/)).toBeTruthy();
    expect(within(card).getByRole("link", { name: "INC-104" }).getAttribute("href")).toBe(`/incident/${INC}`);
    expect(within(card).getByText("LOCAL_STACK")).toBeTruthy();
    expect(within(card).getByText("qwen3-30b")).toBeTruthy();
    const gate = screen.getByText("Let a restart run unattended").closest("section")!;
    expect(within(gate).getByText("Serious")).toBeTruthy();
    expect(within(gate).getByText(/Decision gate/)).toBeTruthy();
  });

  it("copes with a review that has no incident", async () => {
    onlyConcern([review({ incident_id: null, incident_ref: null })]);
    page();
    expect(await screen.findByText("No incident")).toBeTruthy();
  });

  it("reads again with the filters chosen: one verdict, one agent, one mark", async () => {
    page();
    await screen.findByText("Planned a restart of the loader");
    fetchOversightReviews.mockClear();
    fireEvent.change(screen.getByLabelText("Verdict"), { target: { value: "ok" } });
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalledWith({ product: "RITESYNC", verdict: "ok", agent: undefined, human: "none", limit: 30 }));
    fireEvent.change(screen.getByLabelText("Decided by"), { target: { value: "verify" } });
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalledWith({ product: "RITESYNC", verdict: "ok", agent: "verify", human: "none", limit: 30 }));
    fireEvent.change(screen.getByLabelText(/mark$/), { target: { value: "disagreed" } });
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalledWith({ product: "RITESYNC", verdict: "ok", agent: "verify", human: "disagreed", limit: 30 }));
  });

  it("asks for any verdict and any mark with no filter at all", async () => {
    page();
    await screen.findByText("Planned a restart of the loader");
    fetchOversightReviews.mockClear();
    fireEvent.change(screen.getByLabelText("Verdict"), { target: { value: "all" } });
    fireEvent.change(screen.getByLabelText(/mark$/), { target: { value: "any" } });
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalledWith({ product: "RITESYNC", verdict: undefined, agent: undefined, human: undefined, limit: 30 }));
  });

  it("offers every decider, by its console name", async () => {
    page();
    const select = await screen.findByLabelText("Decided by");
    const names = within(select)
      .getAllByRole("option")
      .map((o) => o.textContent);
    expect(names).toEqual(["Anyone", "Detect agent", "Diagnose agent", "Decision agent", "Verify agent", "Decision gate", "A person"]);
  });

  it("says so when nothing flagged is waiting", async () => {
    fetchOversightReviews.mockResolvedValue([]);
    page();
    expect(await screen.findByText("No reviews here.")).toBeTruthy();
    expect(screen.getByText(/Nothing flagged is waiting for a person/)).toBeTruthy();
  });

  it("asks for more when a full page came back", async () => {
    fetchOversightReviews.mockImplementation(() => Promise.resolve(Array.from({ length: 30 }, (_, n) => review({ id: `r${n}`, decision_summary: `Decision ${n}` }))));
    page();
    await screen.findAllByText("Decision 0");
    fetchOversightReviews.mockClear();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    });
    await waitFor(() => expect(fetchOversightReviews).toHaveBeenCalledWith(expect.objectContaining({ limit: 60 })));
  });

  it("shows a failure to read the list", async () => {
    fetchOversightReviews.mockImplementation(() => new Promise((_, reject) => setTimeout(() => reject(new ApiError("Boom", "INTERNAL", 500)), 0)));
    page();
    expect(await screen.findAllByText(/Boom/)).toBeTruthy();
  });
});

describe("agreeing and disagreeing", () => {
  const click = async (name: string) => {
    await screen.findByText("Planned a restart of the loader");
    const card = screen.getByText("Planned a restart of the loader").closest("section")!;
    await act(async () => {
      fireEvent.click(within(card).getByRole("button", { name }));
    });
  };

  it("agrees with an optional note and reads the lists again", async () => {
    ask.mockResolvedValue("");
    page();
    await click("Agree");
    expect(ask.mock.calls[0]![0]).toMatchObject({ title: "Agree with this review?", reasonOptional: true, ok: "Agree" });
    expect(markReview).toHaveBeenCalledWith("r1", "agreed", "");
    expect(toast).toHaveBeenCalledWith("Marked as agreed.", "ok");
    await waitFor(() => expect(fetchOversightReviews.mock.calls.length).toBeGreaterThan(2));
  });

  it("disagrees with a note that is required", async () => {
    ask.mockResolvedValue("The service was failing");
    page();
    await click("Disagree");
    const options = ask.mock.calls[0]![0] as { title: string; reasonOptional?: boolean; reason: string };
    expect(options.title).toBe("Disagree with this review?");
    expect(options.reasonOptional).toBeFalsy();
    expect(options.reason).toBe("What did it get wrong?");
    expect(markReview).toHaveBeenCalledWith("r1", "disagreed", "The service was failing");
    expect(toast).toHaveBeenCalledWith("Marked as disagreed.", "ok");
  });

  it("does nothing when the dialog is cancelled", async () => {
    ask.mockResolvedValue(null);
    page();
    await click("Agree");
    expect(markReview).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("shows ALREADY_MARKED as information, not an error", async () => {
    ask.mockResolvedValue("");
    markReview.mockRejectedValue(new ApiError("Already marked", "ALREADY_MARKED", 409, { human_by: "carol.smith@example.com" }));
    page();
    await click("Agree");
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith("It was already marked by Carol Smith.", "info");
  });

  it("shows any other failure as an error", async () => {
    ask.mockResolvedValue("Wrong");
    markReview.mockRejectedValue(new ApiError("No.", "FORBIDDEN", 403));
    page();
    await click("Disagree");
    expect(toast).toHaveBeenCalledWith("No.", "bad");
  });

  it("offers the buttons to an Admin who cannot approve", async () => {
    can = { approve: false, admin: true };
    ask.mockResolvedValue(null);
    page();
    await click("Agree");
    expect(ask).toHaveBeenCalled();
  });

  it("offers no buttons to someone who can neither approve nor administer", async () => {
    can = { approve: false, admin: false };
    page();
    const card = (await screen.findByText("Planned a restart of the loader")).closest("section")!;
    expect(within(card).queryByRole("button")).toBeNull();
    expect(within(card).getByText(/Only people who can approve actions mark reviews/)).toBeTruthy();
  });

  it("shows a marked review with who marked it and the note, and no buttons", async () => {
    onlyConcern([
      review({ human_verdict: "disagreed", human_by: "jane.doe@rite.digital", human_at: new Date().toISOString(), human_note: "It was failing" }),
    ]);
    page();
    const card = (await screen.findByText("Planned a restart of the loader")).closest("section")!;
    expect(within(card).getByText("A person disagreed")).toBeTruthy();
    expect(within(card).getByText(/Jane Doe disagreed/)).toBeTruthy();
    expect(within(card).getByText("It was failing")).toBeTruthy();
    expect(within(card).queryByRole("button")).toBeNull();
  });
});
