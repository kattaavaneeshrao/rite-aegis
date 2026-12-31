import { act, fireEvent, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CodeWork } from "../api/types";

const postMock = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let canApprove = true;

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  post: (...a: unknown[]) => postMock(...a),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { approve: canApprove, manage: true } }) }));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...a: unknown[]) => ask(...a), toast }) }));

import { ApiError } from "../api/client";
import { RevertPrButton, canRevert, revertCodeFix } from "./RevertPrButton";

const ID = "3f2b8c1e-5d4a-4e7b-9a10-2c6d8e0f1a23";
const REVERT = "https://github.com/rite/ritesync/pull/57";

const work = (over: Partial<CodeWork> = {}): CodeWork => ({
  work_item_id: "wi1",
  status: "RESOLVED",
  round: 1,
  max_rounds: 3,
  not_reproduced: false,
  mr_url: "https://github.com/rite/ritesync/pull/42",
  incident_id: "i1",
  not_reproduced_reason: null,
  approval: { approval_id: "ap1", approver: "a@x", requester: "r@x", reason: "ok", approved_at: "x" },
  repository: "rite/x",
  base_branch: "main",
  open_question: null,
  end_reason: null,
  end_detail: null,
  summary: null,
  attempts: 1,
  last_error: null,
  next_attempt_at: null,
  work_item_count: 1,
  created_at: "x",
  updated_at: "x",
  ...over,
});

let client: QueryClient;
const view = (w: CodeWork) =>
  render(
    <QueryClientProvider client={client}>
      <RevertPrButton id={ID} work={w} />
    </QueryClientProvider>,
  );
const click = (el: HTMLElement) =>
  act(async () => {
    fireEvent.click(el);
  });

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  canApprove = true;
  postMock.mockReset();
  ask.mockReset();
  toast.mockReset();
});
afterEach(() => vi.restoreAllMocks());

describe("canRevert", () => {
  it.each(["MERGED", "DEPLOYING", "POST_QA", "RESOLVED"] as const)("allows a %s fix", (status) => {
    expect(canRevert(work({ status }))).toBe(true);
  });
  it("allows a fix that failed after the merge (Post QA failed again, or the deployment was never confirmed)", () => {
    expect(canRevert(work({ status: "FAILED", end_reason: "post_qa_retry_exhausted" }))).toBe(true);
    expect(canRevert(work({ status: "FAILED", end_reason: "deploy_not_confirmed" }))).toBe(true);
  });
  it("refuses everything before a merge", () => {
    for (const status of ["CODING", "PR_OPEN", "DONE", "NEEDS_INFO", "CLOSED", "CANCELLED", "SUBMITTING"] as const) {
      expect(canRevert(work({ status }))).toBe(false);
    }
    expect(canRevert(work({ status: "FAILED", end_reason: "rounds_exhausted" }))).toBe(false);
    expect(canRevert(work({ work_item_id: null }))).toBe(false);
  });
});

describe("RevertPrButton", () => {
  it("shows the button for a merged fix", () => {
    view(work());
    expect(screen.getByRole("button", { name: /Revert PR/ })).toBeTruthy();
  });

  it("shows nothing before the merge, or to someone who may not approve", () => {
    view(work({ status: "DONE" }));
    expect(screen.queryByRole("button")).toBeNull();
    canApprove = false;
    view(work());
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("asks for a reason, sends it, and then shows the revert pull request with a link", async () => {
    ask.mockResolvedValue("  Post QA failed on the fix  ");
    postMock.mockResolvedValue(work({ revert_pr_url: REVERT, revert_pr_number: 57 }));
    view(work());

    await click(screen.getByRole("button", { name: /Revert PR/ }));

    expect(ask).toHaveBeenCalledOnce();
    expect(ask.mock.calls[0]![0]).toMatchObject({ reason: expect.any(String), tone: "bad" });
    expect(postMock).toHaveBeenCalledWith(`/api/v1/incidents/${ID}/sdlc/revert`, { reason: "Post QA failed on the fix" });
    const status = await screen.findByRole("status");
    expect(status.textContent).toBe("Revert PR #57 opened - View on GitHub");
    const a = screen.getByRole("link", { name: "View on GitHub" }) as HTMLAnchorElement;
    expect(a.href).toBe(REVERT);
    expect(a.rel).toContain("noopener");
    expect(screen.queryByRole("button")).toBeNull();
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("revert pull request is open"), "ok");
  });

  it("sends nothing when the dialog is cancelled", async () => {
    ask.mockResolvedValue(null);
    view(work());
    await click(screen.getByRole("button", { name: /Revert PR/ }));
    expect(postMock).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: /Revert PR/ })).toBeTruthy();
  });

  it("says why the host cannot revert, and keeps the button", async () => {
    ask.mockResolvedValue("Revert it");
    postMock.mockRejectedValue(new ApiError("Bitbucket Cloud cannot revert a pull request through its API", "REVERT_NOT_SUPPORTED", 422));
    view(work());

    await click(screen.getByRole("button", { name: /Revert PR/ }));

    expect(toast).toHaveBeenCalledWith("Bitbucket Cloud cannot revert a pull request through its API", "info");
    expect(screen.getByRole("button", { name: /Revert PR/ })).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows an opened revert from the summary, with no button", () => {
    view(work({ revert_pr_url: REVERT, revert_pr_number: 57 }));
    expect(screen.getByRole("status").textContent).toBe("Revert PR #57 opened - View on GitHub");
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("never links an address that is not http(s)", () => {
    view(work({ revert_pr_url: "local://acme/shop/pull/9", revert_pr_number: 9 }));
    expect(screen.queryByRole("link")).toBeNull();
    expect(screen.getByRole("status").textContent).toContain("local://acme/shop/pull/9");
  });

  it("revertCodeFix posts the trimmed reason to Aegis", async () => {
    postMock.mockResolvedValue(work());
    await revertCodeFix(ID, " why ");
    expect(postMock).toHaveBeenCalledWith(`/api/v1/incidents/${ID}/sdlc/revert`, { reason: "why" });
  });
});
