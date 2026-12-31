import { afterEach, describe, expect, it, vi } from "vitest";
import { INSTRUCTION_MAX, INSTRUCTION_MIN, instructionProblem } from "../incidents/wording";
import { decideFixRecord, fetchFixRecord, fetchFixRecords } from "./catalog";
import { decide, fetchPlans, fetchVerification } from "./incidents";

function answer(status: number, body: unknown) {
  const fetchMock = vi.fn().mockResolvedValue({ ok: status < 400, status, json: () => Promise.resolve(body) });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

afterEach(() => vi.unstubAllGlobals());

describe("rejecting an approval", () => {
  const sent = (fetchMock: ReturnType<typeof vi.fn>) => JSON.parse((fetchMock.mock.calls[0]![1] as RequestInit).body as string);

  it("sends the instruction with the reason", async () => {
    const fetchMock = answer(200, { success: true, data: {} });
    await decide("ap1", false, "Wrong table", "Use A03");
    expect(fetchMock.mock.calls[0]![0]).toBe("/api/v1/approvals/ap1:reject");
    expect(sent(fetchMock)).toEqual({ reason: "Wrong table", instruction: "Use A03" });
  });

  it("leaves the instruction out when there is none, and when approving", async () => {
    const reject = answer(200, { success: true, data: {} });
    await decide("ap1", false, "Not now", "");
    expect(sent(reject)).toEqual({ reason: "Not now" });
    const approve = answer(200, { success: true, data: {} });
    await decide("ap1", true, "Fine", "ignored");
    expect(approve.mock.calls[0]![0]).toBe("/api/v1/approvals/ap1:approve");
    expect(sent(approve)).toEqual({ reason: "Fine" });
  });

  it("rejects with only an instruction, sending no reason", async () => {
    const fetchMock = answer(200, { success: true, data: {} });
    await decide("ap1", false, "", "  Use A03 on orders instead  ");
    expect(fetchMock.mock.calls[0]![0]).toBe("/api/v1/approvals/ap1:reject");
    expect(sent(fetchMock)).toEqual({ instruction: "Use A03 on orders instead" });
  });

  it("does not call the service for a rejection with neither a reason nor an instruction", async () => {
    const fetchMock = answer(200, { success: true, data: {} });
    await expect(decide("ap1", false, "  ", "")).rejects.toThrow("Give a reason, or an instruction for the Decision agent.");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("does not call the service for an instruction outside 3 to 1000 characters", async () => {
    const fetchMock = answer(200, { success: true, data: {} });
    await expect(decide("ap1", false, "Wrong table", "no")).rejects.toThrow("3 to 1000");
    await expect(decide("ap1", false, "", "x".repeat(1001))).rejects.toThrow("3 to 1000");
    expect(fetchMock).not.toHaveBeenCalled();
    await decide("ap1", false, "", "x".repeat(1000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("the instruction length", () => {
  it("is 3 to 1000 characters once trimmed, and an empty one is no instruction", () => {
    expect([INSTRUCTION_MIN, INSTRUCTION_MAX]).toEqual([3, 1000]);
    expect(instructionProblem("")).toBeNull();
    expect(instructionProblem("   ")).toBeNull();
    expect(instructionProblem("ab")).toMatch(/3 to 1000/);
    expect(instructionProblem("  ab  ")).toMatch(/3 to 1000/);
    expect(instructionProblem("abc")).toBeNull();
    expect(instructionProblem("x".repeat(1000))).toBeNull();
    expect(instructionProblem("x".repeat(1001))).toMatch(/3 to 1000/);
  });
});

describe("the Planning rounds", () => {
  it("are listed from the plans endpoint, as the service sends them", async () => {
    const item = { round: 1, decision_id: "d1", decision_seq: 1, plan_kind: "action_plan", steps: [], tier: "approve" };
    const fetchMock = answer(200, { success: true, data: [item] });
    expect(await fetchPlans("inc1")).toEqual([item]);
    expect(fetchMock.mock.calls[0]![0]).toBe("/api/v1/incidents/inc1/plans");
  });

  it("fail on an error, a 404 included", async () => {
    answer(404, { success: false, data: null, error: { code: "NOT_FOUND", message: "No such incident" } });
    await expect(fetchPlans("inc1")).rejects.toThrow("No such incident");
    answer(500, { success: false, data: null, error: { code: "INTERNAL", message: "Broken" } });
    await expect(fetchPlans("inc1")).rejects.toThrow("Broken");
  });
});

describe("Verify's result", () => {
  it("is read from the verification endpoint", async () => {
    const body = { state: "checking", attempt: 1, window_seconds: 600, checks: [], next: null };
    const fetchMock = answer(200, { success: true, data: body });
    expect(await fetchVerification("inc1")).toEqual(body);
    expect(fetchMock.mock.calls[0]![0]).toBe("/api/v1/incidents/inc1/verification");
  });

  it("is null when Verify never ran", async () => {
    answer(404, { success: false, data: null, error: { code: "VERIFICATION_NOT_FOUND", message: "Verify has not run" } });
    expect(await fetchVerification("inc1")).toBeNull();
  });

  it("fails on any other error, a 404 for the incident included", async () => {
    answer(404, { success: false, data: null, error: { code: "NOT_FOUND", message: "No such incident" } });
    await expect(fetchVerification("inc1")).rejects.toThrow("No such incident");
    answer(500, { success: false, data: null, error: { code: "INTERNAL", message: "Broken" } });
    await expect(fetchVerification("inc1")).rejects.toThrow("Broken");
  });
});

describe("fix records", () => {
  it("are listed for a product and status, leaving out what is not given", async () => {
    const fetchMock = answer(200, { success: true, data: [] });
    await fetchFixRecords({ product: "RITESYNC", status: "pending", limit: 50 });
    expect(fetchMock.mock.calls[0]![0]).toBe("/api/v1/fix-records?product=RITESYNC&status=pending&limit=50");
    await fetchFixRecords({ status: "approved", offset: 0 });
    expect(fetchMock.mock.calls[1]![0]).toBe("/api/v1/fix-records?status=approved");
    await fetchFixRecords({ limit: 10, offset: 20 });
    expect(fetchMock.mock.calls[2]![0]).toBe("/api/v1/fix-records?limit=10&offset=20");
  });

  it("are read one at a time", async () => {
    const fetchMock = answer(200, { success: true, data: { id: "fr1" } });
    expect(await fetchFixRecord("fr1")).toEqual({ id: "fr1" });
    expect(fetchMock.mock.calls[0]![0]).toBe("/api/v1/fix-records/fr1");
  });

  it("are approved and rejected with a trimmed reason", async () => {
    const approve = answer(200, { success: true, data: { id: "fr1", status: "approved" } });
    await decideFixRecord("fr1", true, "  Matches what we did  ");
    expect(approve.mock.calls[0]![0]).toBe("/api/v1/fix-records/fr1:approve");
    expect(JSON.parse((approve.mock.calls[0]![1] as RequestInit).body as string)).toEqual({ reason: "Matches what we did" });
    const reject = answer(200, { success: true, data: { id: "fr1", status: "rejected" } });
    await decideFixRecord("fr1", false, "Wrong cause");
    expect(reject.mock.calls[0]![0]).toBe("/api/v1/fix-records/fr1:reject");
  });

  it("do not call the service for a reason outside 3 to 500 characters", async () => {
    const fetchMock = answer(200, { success: true, data: {} });
    await expect(decideFixRecord("fr1", true, " ab ")).rejects.toThrow("3 to 500");
    await expect(decideFixRecord("fr1", false, "x".repeat(501))).rejects.toThrow("3 to 500");
    expect(fetchMock).not.toHaveBeenCalled();
    await decideFixRecord("fr1", true, "x".repeat(500));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("report ALREADY_DECIDED as the service's 409", async () => {
    answer(409, { success: false, data: null, error: { code: "ALREADY_DECIDED", message: "Already approved", details: { decided_by: "carol@example.com" } } });
    await expect(decideFixRecord("fr1", true, "Fine by me")).rejects.toMatchObject({ code: "ALREADY_DECIDED", status: 409 });
  });
});
