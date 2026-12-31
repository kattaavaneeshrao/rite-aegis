import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { FixRecord } from "../api/types";

const fetchFixRecords = vi.fn();
const decideFixRecord = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let canApprove = true;

vi.mock("../api/catalog", async (original) => ({
  ...(await original<typeof import("../api/catalog")>()),
  fetchFixRecords: (...args: unknown[]) => fetchFixRecords(...args),
  decideFixRecord: (...args: unknown[]) => decideFixRecord(...args),
}));
vi.mock("../console", () => ({ useHere: () => ({ product: { key: "RITESYNC", name: "RiteSync" }, env: { key: "LOCAL_STACK" } }) }));
vi.mock("../session", () => ({
  useSession: () => ({ can: { approve: canApprove, admin: true }, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...args: unknown[]) => ask(...args), toast }) }));

import { FixRecords } from "./FixRecords";

const record = (over: Partial<FixRecord> = {}): FixRecord => ({
  id: "fr1",
  incident_id: "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23",
  incident_ref: "INC-104",
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  title: "Orders table stopped loading",
  root_cause: "The loader's queue was stuck after a lock timeout.",
  resolution: "Re-queued the table, which loaded again.",
  resolution_type: "action",
  verification_outcome: "Quiet for 10 minutes; the probe answered.",
  actions: ["A01"],
  drafted_by: "verify",
  drafted_at: new Date(Date.now() - 600_000).toISOString(),
  status: "pending",
  decided_by: null,
  decided_at: null,
  decision_reason: null,
  kb_pushed: false,
  ...over,
});

function page() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <FixRecords />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  fetchFixRecords.mockReset();
  decideFixRecord.mockReset();
  ask.mockReset();
  toast.mockClear();
  canApprove = true;
  fetchFixRecords.mockResolvedValue([record()]);
  decideFixRecord.mockResolvedValue(record({ status: "approved" }));
});

describe("the Fix records tab", () => {
  it("lists the product's pending records by default, each with its facts and a link to the incident", async () => {
    page();
    expect(await screen.findByText("Orders table stopped loading")).toBeTruthy();
    expect(fetchFixRecords).toHaveBeenCalledWith({ product: "RITESYNC", status: "pending", limit: 50 });
    expect(screen.getByText("The loader's queue was stuck after a lock timeout.")).toBeTruthy();
    expect(screen.getByText("Re-queued the table, which loaded again.")).toBeTruthy();
    expect(screen.getByText("A01")).toBeTruthy();
    expect(screen.getByText(/Quiet for 10 minutes/)).toBeTruthy();
    expect(screen.getByText(/Drafted by Verify agent/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "INC-104" }).getAttribute("href")).toBe("/incident/3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23");
    expect(screen.getByRole("button", { name: "Approve" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "Reject" })).toBeTruthy();
  });

  it("says when a record came from the fallback, and when it was fixed by hand", async () => {
    fetchFixRecords.mockResolvedValue([record({ drafted_by: "fallback", resolution_type: "manual", actions: [] })]);
    page();
    expect(await screen.findByText(/Drafted by the fallback/)).toBeTruthy();
    expect(screen.getByText("What fixed it (by hand)")).toBeTruthy();
  });

  it("says there is nothing waiting when the list is empty", async () => {
    fetchFixRecords.mockResolvedValue([]);
    page();
    expect(await screen.findByText("No fix records.")).toBeTruthy();
    expect(screen.getByText(/Verify drafts a record and it appears here/)).toBeTruthy();
  });

  it("reads again for the status chosen in the filter", async () => {
    page();
    await screen.findByText("Orders table stopped loading");
    fetchFixRecords.mockResolvedValue([record({ id: "fr2", title: "Index rebuilt", status: "approved", kb_pushed: true, decided_by: "jane.doe@rite.digital", decision_reason: "Matches what we did", decided_at: new Date().toISOString() })]);
    fireEvent.change(screen.getByLabelText("Show"), { target: { value: "approved" } });
    expect(await screen.findByText("Index rebuilt")).toBeTruthy();
    expect(fetchFixRecords).toHaveBeenLastCalledWith({ product: "RITESYNC", status: "approved", limit: 50 });
    expect(screen.getByText("in knowledge base")).toBeTruthy();
    expect(screen.getByText(/Approved by Jane Doe/)).toBeTruthy();
    expect(screen.getByText("Matches what we did")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();
  });

  it("says an approved record is still waiting to reach the knowledge base", async () => {
    fetchFixRecords.mockResolvedValue([record({ status: "approved", kb_pushed: false, decided_by: "jane.doe@rite.digital", decision_reason: "Good" })]);
    page();
    expect(await screen.findByText("waiting to reach the knowledge base")).toBeTruthy();
    expect(screen.queryByText("in knowledge base")).toBeNull();
  });

  it("shows a rejected record with who rejected it and why, and no buttons", async () => {
    fetchFixRecords.mockResolvedValue([record({ status: "rejected", decided_by: "jane.doe@rite.digital", decision_reason: "The cause is wrong" })]);
    page();
    expect(await screen.findByText(/Rejected by Jane Doe/)).toBeTruthy();
    expect(screen.getByText("The cause is wrong")).toBeTruthy();
    expect(screen.queryByText("in knowledge base")).toBeNull();
    expect(screen.queryByRole("button", { name: "Reject" })).toBeNull();
  });

  it("asks for more when a full page came back", async () => {
    fetchFixRecords.mockResolvedValue(Array.from({ length: 50 }, (_, n) => record({ id: `fr${n}`, title: `Record ${n}` })));
    page();
    await screen.findByText("Record 0");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Show more" }));
    });
    await waitFor(() => expect(fetchFixRecords).toHaveBeenLastCalledWith({ product: "RITESYNC", status: "pending", limit: 100 }));
  });

  it("shows a failure to read the list", async () => {
    fetchFixRecords.mockImplementation(() => new Promise((_, reject) => setTimeout(() => reject(new ApiError("Boom", "INTERNAL", 500)), 0)));
    page();
    expect(await screen.findByText(/Boom/)).toBeTruthy();
  });
});

describe("approving and rejecting a fix record", () => {
  const click = async (name: string) => {
    await screen.findByText("Orders table stopped loading");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name }));
    });
  };

  it("asks for a reason, approves with it, and reads the list again", async () => {
    ask.mockResolvedValue("Matches what happened");
    page();
    await click("Approve");
    const options = ask.mock.calls[0]![0] as { title: string; reason: string; ok: string };
    expect(options).toMatchObject({ title: "Approve this fix record?", reason: "Reason", ok: "Approve" });
    expect(decideFixRecord).toHaveBeenCalledWith("fr1", true, "Matches what happened");
    expect(toast).toHaveBeenCalledWith("Approved: it goes to the knowledge base.", "ok");
    await waitFor(() => expect(fetchFixRecords.mock.calls.length).toBeGreaterThan(1));
  });

  it("asks for a reason and rejects with it", async () => {
    ask.mockResolvedValue("The cause is wrong");
    page();
    await click("Reject");
    expect((ask.mock.calls[0]![0] as { title: string; tone: string }).title).toBe("Reject this fix record?");
    expect(decideFixRecord).toHaveBeenCalledWith("fr1", false, "The cause is wrong");
    expect(toast).toHaveBeenCalledWith("Rejected: it stays out of the knowledge base.", "info");
  });

  it("does nothing when the dialog is cancelled", async () => {
    ask.mockResolvedValue(null);
    page();
    await click("Approve");
    expect(decideFixRecord).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
  });

  it("shows ALREADY_DECIDED as information, not an error, and reads the list again", async () => {
    ask.mockResolvedValue("Fine by me");
    decideFixRecord.mockRejectedValue(new ApiError("Already approved", "ALREADY_DECIDED", 409, { decided_by: "carol@example.com" }));
    page();
    await click("Approve");
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith("It was already decided: carol@example.com.", "info");
    await waitFor(() => expect(fetchFixRecords.mock.calls.length).toBeGreaterThan(1));
  });

  it("shows any other failure as an error", async () => {
    ask.mockResolvedValue("Fine by me");
    decideFixRecord.mockRejectedValue(new ApiError("No.", "FORBIDDEN", 403));
    page();
    await click("Reject");
    expect(toast).toHaveBeenCalledWith("No.", "bad");
  });

  it("offers no buttons to someone who cannot approve", async () => {
    canApprove = false;
    page();
    const card = (await screen.findByText("Orders table stopped loading")).closest("section")!;
    expect(within(card).queryByRole("button")).toBeNull();
    expect(within(card).getByText(/Only people who can approve actions decide fix records/)).toBeTruthy();
  });
});
