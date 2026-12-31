import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { Approval } from "../api/types";

const toast = vi.fn();
const decide = vi.fn();
const askDetailed = vi.fn();

vi.mock("../api/incidents", () => ({
  decide: (...args: unknown[]) => decide(...args),
  fetchActions: () => Promise.resolve([]),
  confirmIncident: vi.fn(),
  dismissIncident: vi.fn(),
}));
vi.mock("../session", () => ({
  useSession: () => ({
    user: { email: "bob@example.com" },
    can: { manage: true, approve: true, stop: true, admin: false },
    withFreshSignIn: <T,>(action: () => Promise<T>) => action(),
  }),
}));
vi.mock("../ui/overlays", () => ({
  useOverlays: () => ({ ask: () => Promise.resolve("looks right"), askDetailed: (...args: unknown[]) => askDetailed(...args), toast }),
}));

import { ApprovalCard } from "./parts";

const approval = (state: Approval["state"]): Approval =>
  ({
    id: "ap1",
    incident_id: "inc1",
    product: "ritesync",
    environment: "dev",
    action_code: "A01",
    entity: "orders",
    parameters: {},
    preview: {},
    state,
    requested_by: "alice@example.com",
    raised_by: null,
    requested_at: "2026-10-22T10:00:00Z",
    escalate_at: "2026-10-22T11:00:00Z",
    expires_at: "2026-10-22T12:00:00Z",
    decided_by: null,
    decided_at: null,
    decision_reason: null,
    gate_check: 8,
  }) as unknown as Approval;

function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const view = (a: Approval) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ApprovalCard a={a} showIncident={false} />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const utils = render(view(approval("pending")));
  return { ...utils, view, invalidate };
}

/** Clicks Approve and lets the dialog and the request settle. */
async function clickApprove() {
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /Approve/ }));
  });
}

describe("a decision that is accepted but not yet recorded", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    askDetailed.mockReset();
    askDetailed.mockResolvedValue({ reason: "looks right", extra: "" });
    toast.mockClear();
    decide.mockReset();
  });
  afterEach(() => vi.useRealTimers());

  it("keeps Approve and Reject off, and looks again, until the approval is no longer pending", async () => {
    decide.mockResolvedValue({ approval: approval("pending"), settled: false });
    const { rerender, view, invalidate } = setup();
    await clickApprove();

    expect(toast).toHaveBeenCalledWith("Decision accepted; it's being recorded.", "ok");
    expect(screen.getByText("Recording your decision…")).toBeTruthy();
    expect((screen.getByRole("button", { name: /Approve/ }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: /Reject/ }) as HTMLButtonElement).disabled).toBe(true);

    invalidate.mockClear();
    await act(async () => {
      vi.advanceTimersByTime(3_000);
    });
    expect(invalidate).toHaveBeenCalledTimes(6); // two looks, each refreshing incidents, approvals and the incident
    expect((screen.getByRole("button", { name: /Approve/ }) as HTMLButtonElement).disabled).toBe(true);

    // The refetch brings the recorded state: the buttons and the note are gone, and the polling stops.
    rerender(view(approval("approved")));
    expect(screen.queryByRole("button", { name: /Approve/ })).toBeNull();
    expect(screen.queryByText("Recording your decision…")).toBeNull();
    invalidate.mockClear();
    await act(async () => {
      vi.advanceTimersByTime(10_000);
    });
    expect(invalidate).not.toHaveBeenCalled();
  });

  it("gives the buttons back after 30 s if it is still pending", async () => {
    decide.mockResolvedValue({ approval: approval("pending"), settled: false });
    setup();
    await clickApprove();
    await act(async () => {
      vi.advanceTimersByTime(30_000);
    });
    expect((screen.getByRole("button", { name: /Approve/ }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText("Recording your decision…")).toBeNull();
  });

  it("leaves the buttons on when the decision was recorded at once", async () => {
    decide.mockResolvedValue({ approval: approval("approved"), settled: true });
    setup();
    await clickApprove();
    expect(screen.queryByText("Recording your decision…")).toBeNull();
    expect((screen.getByRole("button", { name: /Approve/ }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("shows ALREADY_DECIDED as information, not an error, and refreshes", async () => {
    decide.mockRejectedValue(new ApiError("This approval was already approved by carol@example.com", "ALREADY_DECIDED", 409, { state: "approved", decided_by: "carol@example.com" }));
    const { invalidate } = setup();
    await clickApprove();
    expect(toast).toHaveBeenCalledTimes(1);
    expect(toast).toHaveBeenCalledWith("It was already decided: carol@example.com.", "info");
    expect(invalidate).toHaveBeenCalled();
  });

  it("still shows other failures as errors", async () => {
    decide.mockRejectedValue(new ApiError("No.", "FORBIDDEN", 403));
    setup();
    await clickApprove();
    expect(toast).toHaveBeenCalledWith("No.", "bad");
  });
});

describe("rejecting with an instruction for the Decision agent", () => {
  beforeEach(() => {
    toast.mockClear();
    decide.mockReset();
    decide.mockResolvedValue({ approval: approval("rejected"), settled: true });
    askDetailed.mockReset();
  });

  const clickReject = async () => {
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Reject/ }));
    });
  };

  it("asks for the instruction in the reject dialog, with its hint, and sends it with the reason", async () => {
    askDetailed.mockResolvedValue({ reason: "Wrong table", extra: "Use A03 on orders instead" });
    setup();
    await clickReject();
    const options = askDetailed.mock.calls[0]![0] as { extra?: { label: string; hint?: string } };
    expect(options.extra?.label).toBe("Instruction for the Decision agent");
    expect(options.extra?.hint).toContain("The Decision agent will make a new plan that follows this.");
    expect(options.extra).toMatchObject({ min: 3, max: 1000 });
    expect((options as { reasonOrExtra?: boolean }).reasonOrExtra).toBe(true);
    expect(decide).toHaveBeenCalledWith("ap1", false, "Wrong table", "Use A03 on orders instead");
    expect(toast).toHaveBeenCalledWith("Rejected: nothing runs.", "info");
  });

  it("sends a rejection without an instruction when the box is left empty", async () => {
    askDetailed.mockResolvedValue({ reason: "Not now", extra: "" });
    setup();
    await clickReject();
    expect(decide).toHaveBeenCalledWith("ap1", false, "Not now", "");
  });

  it("rejects with only an instruction, the reason left empty", async () => {
    askDetailed.mockResolvedValue({ reason: "", extra: "Use A03 on orders instead" });
    setup();
    await clickReject();
    expect(decide).toHaveBeenCalledWith("ap1", false, "", "Use A03 on orders instead");
    expect(toast).toHaveBeenCalledWith("Rejected: nothing runs.", "info");
  });

  it("does not offer the instruction box when approving", async () => {
    askDetailed.mockResolvedValue({ reason: "Fine", extra: "" });
    setup();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Approve/ }));
    });
    expect((askDetailed.mock.calls[0]![0] as { extra?: unknown }).extra).toBeUndefined();
    expect((askDetailed.mock.calls[0]![0] as { reasonOrExtra?: boolean }).reasonOrExtra).toBe(false);
  });

  it("sends nothing when the dialog is cancelled", async () => {
    askDetailed.mockResolvedValue(null);
    setup();
    await clickReject();
    expect(decide).not.toHaveBeenCalled();
  });
});

describe("a rejected approval", () => {
  const rejected = (over: Partial<Approval>): Approval => ({ ...approval("rejected"), decided_by: "bob@example.com", decided_at: "2026-10-22T10:30:00Z", ...over });
  const show = (a: Approval) => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ApprovalCard a={a} showIncident={false} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
  };

  it("shows the instruction the person gave Planning, next to their reason", () => {
    const { container } = show(rejected({ decision_reason: "Wrong table", decision_instruction: "Use A03 on orders instead" }));
    expect(container.textContent).toContain("by bob@example.com: Wrong table");
    expect(container.querySelector("blockquote.quote")?.textContent).toBe("Use A03 on orders instead");
    expect(screen.getByText("Instruction for the Decision agent")).toBeTruthy();
  });

  it("shows only the instruction when the reason is the one the service wrote from it", () => {
    const { container } = show(
      rejected({ decision_reason: "Rejected with an instruction for Planning: Use A03", decision_instruction: "Use A03" }),
    );
    expect(container.textContent).not.toContain("Rejected with an instruction");
    expect(container.querySelector("blockquote.quote")?.textContent).toBe("Use A03");
  });

  it("shows no instruction row when there is none", () => {
    const { container } = show(rejected({ decision_reason: "Not now", decision_instruction: null }));
    expect(container.querySelector("blockquote.quote")).toBeNull();
  });
});
