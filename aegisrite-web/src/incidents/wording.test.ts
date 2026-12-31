import { describe, expect, it } from "vitest";
import type { IncidentEvent, NewEventType } from "../api/types";
import { STATE } from "../ui/kit";
import { givenReason, PLAN_KIND_LABELS, relationLabel, STATE_LABELS, timelineSentence, toolLabel, windowLabel } from "./wording";

const event = (type: string, data: Record<string, unknown> = {}): IncidentEvent =>
  ({ seq: 1, type, occurred_at: "2026-10-29T10:00:00Z", actor: "system", actor_type: "system", data }) as IncidentEvent;

describe("the wording of Aegis v2", () => {
  it("says a code fix is awaited, the same in both places that name states", () => {
    expect(STATE_LABELS.AWAITING_CODE_FIX).toBe("Waiting for a code fix");
    expect(STATE.AWAITING_CODE_FIX).toBe("Waiting for a code fix");
  });

  it("words every new event, in lower or upper case", () => {
    const types: NewEventType[] = [
      "DIAGNOSE_STARTED",
      "DIAGNOSE_COMPLETED",
      "DIAGNOSE_TIMED_OUT",
      "PLAN_PROPOSED",
      "CODE_CHANGE_NEEDED",
      "NO_PLAN",
      "REPLAN_REQUESTED",
      "PLANNING_ROUNDS_EXHAUSTED",
      "VERIFY_STARTED",
      "VERIFY_PASSED",
      "VERIFY_FAILED",
      "VERIFY_RETRY",
      "VERIFY_GAVE_UP",
      "FIX_RECORD_DRAFTED",
      "FIX_RECORD_APPROVED",
      "FIX_RECORD_REJECTED",
    ];
    for (const type of types) {
      const sentence = timelineSentence(event(type));
      expect(sentence.length).toBeGreaterThan(5);
      expect(sentence).not.toContain("_");
      expect(timelineSentence(event(type.toLowerCase()))).toBe(sentence);
    }
  });

  it("gives each new event its plain sentence, from the keys the service sends", () => {
    expect(timelineSentence(event("DIAGNOSE_STARTED"))).toBe("Diagnosis started");
    expect(timelineSentence(event("DIAGNOSE_TIMED_OUT"))).toBe("Diagnosis ran out of time; the Decision went ahead without it");
    expect(timelineSentence(event("PLAN_PROPOSED", { round: 2, decision_id: "d1", fit_score: 0.8, tier: "approve", plan: [] }))).toBe(
      "Decision: a runbook action was proposed (round 2)",
    );
    expect(timelineSentence(event("PLAN_PROPOSED", { round: 1 }))).toBe("Decision: a runbook action was proposed");
    expect(timelineSentence(event("CODE_CHANGE_NEEDED"))).toBe("Decision: a code fix is needed; it waits for approval");
    expect(timelineSentence(event("CODE_CHANGE_NEEDED", { code_change: "Add a null check", reason: "Add a null check", round: 1, concerns: [] }))).toBe(
      "Decision: a code fix is needed; it waits for approval: Add a null check",
    );
    expect(timelineSentence(event("NO_PLAN", { reason: "the table is fine", round: 2 }))).toBe("Decision: no fix proposed: the table is fine");
    expect(timelineSentence(event("REPLAN_REQUESTED", { instruction: "Use A03", round: 2, caused_by: "replan" }))).toBe(
      "A new decision was asked for (round 2): Use A03",
    );
  });

  it("says Planning stopped after the event's max_rounds", () => {
    expect(timelineSentence(event("PLANNING_ROUNDS_EXHAUSTED", { round: 4, max_rounds: 4, instruction: "x", reason: "r" }))).toBe(
      "The Decision stopped after 4 rounds; waiting for people",
    );
    expect(timelineSentence(event("PLANNING_ROUNDS_EXHAUSTED"))).toBe("The Decision stopped after its last round; waiting for people");
  });

  it("shows the instruction on a rejection, and leaves out the reason the service wrote from it", () => {
    const decided = (data: Record<string, unknown>) => timelineSentence(event("APPROVAL_DECIDED", { decision: "rejected", ...data }));
    expect(decided({ reason: "Wrong table" })).toBe("Rejected: Wrong table");
    expect(decided({ reason: "Wrong table", instruction: "Use A03" })).toBe("Rejected: Wrong table · instruction for the Decision agent: Use A03");
    expect(decided({ reason: "Rejected with an instruction for Planning: Use A03", instruction: "Use A03" })).toBe(
      "Rejected · instruction for the Decision agent: Use A03",
    );
    expect(timelineSentence(event("APPROVAL_DECIDED", { decision: "approved", reason: "Fine" }))).toBe("Approved: Fine");
    expect(givenReason("Rejected with an instruction for Planning: Use A03", "Use A03")).toBe("");
    expect(givenReason("Rejected with an instruction for Planning: x", null)).toBe("Rejected with an instruction for Planning: x");
  });

  it("words a box's relation as the scope gives it", () => {
    expect(relationLabel("origin")).toBe("where it started");
    expect(relationLabel("linked")).toBe("linked");
    expect(relationLabel("linked (depends on)")).toBe("linked (depends on)");
  });

  it("still words the old events", () => {
    expect(timelineSentence(event("RELEASED"))).toBe("Released and re-evaluated");
  });

  it("labels the new investigation tools and the plan kinds", () => {
    expect(toolLabel("probe_status")).toBe("Probe status");
    expect(toolLabel("db_activity")).toBe("Database sessions and slow queries");
    expect(toolLabel("log_window")).toBe("Log lines");
    expect(toolLabel("some_new_tool")).toBe("some new tool");
    expect(PLAN_KIND_LABELS).toEqual({ action_plan: "Runbook action", code_change_needed: "Code fix", no_plan: "No fix" });
  });
});

describe("the wording of Verify and fix records", () => {
  it("names the Verifying state in both places that name states", () => {
    expect(STATE_LABELS.VERIFYING).toBe("Verifying");
    expect(STATE.VERIFYING).toBe("Verifying");
  });

  it("says how long a window is", () => {
    expect(windowLabel(600)).toBe("10-minute");
    expect(windowLabel(60)).toBe("1-minute");
    expect(windowLabel(45)).toBe("45-second");
  });

  it("words each Verify event in plain language", () => {
    expect(timelineSentence(event("VERIFY_STARTED", { window_seconds: 600, attempt: 1 }))).toBe("Verification started a 10-minute check");
    expect(timelineSentence(event("VERIFY_STARTED"))).toBe("Verification started a check");
    expect(timelineSentence(event("VERIFY_PASSED"))).toBe("Verification found the fault gone for the whole check; the incident is resolved");
    expect(timelineSentence(event("VERIFY_FAILED", { attempt: 1 }))).toBe("Verification found the fault still there (attempt 1)");
    expect(timelineSentence(event("VERIFY_FAILED"))).toBe("Verification found the fault still there");
    expect(timelineSentence(event("VERIFY_RETRY"))).toBe("Verification found the fault still there; Diagnosis runs again (attempt 2)");
    expect(timelineSentence(event("VERIFY_GAVE_UP"))).toBe("Verification gave up after two attempts; a person needs to decide");
  });

  it("words each fix record event, with the reason when there is one", () => {
    expect(timelineSentence(event("FIX_RECORD_DRAFTED", { drafted_by: "verify" }))).toBe("A fix record was drafted, for a person to review");
    expect(timelineSentence(event("FIX_RECORD_DRAFTED", { drafted_by: "fallback" }))).toBe(
      "A fix record was drafted from the incident's facts, for a person to review",
    );
    expect(timelineSentence(event("FIX_RECORD_APPROVED", { reason: "Matches what we did" }))).toBe(
      "A fix record was approved and goes to the knowledge base: Matches what we did",
    );
    expect(timelineSentence(event("FIX_RECORD_APPROVED"))).toBe("A fix record was approved and goes to the knowledge base");
    expect(timelineSentence(event("FIX_RECORD_REJECTED", { reason: "Wrong cause" }))).toBe("A fix record was rejected: Wrong cause");
    expect(timelineSentence(event("FIX_RECORD_REJECTED"))).toBe("A fix record was rejected");
  });
});
