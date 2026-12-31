import { describe, expect, it } from "vitest";
import type { IncidentEvent } from "../api/types";
import { CODE_ENDED, CODE_STATUS_LABELS, codeEventKey, isCodeEvent, modelRuleMessage, timelineSentence } from "./wording";

const event = (type: string, data: Record<string, unknown> = {}): IncidentEvent =>
  ({ seq: 1, type, occurred_at: "2026-11-03T10:00:00Z", actor: "system", actor_type: "system", data }) as IncidentEvent;
const say = (type: string, data: Record<string, unknown> = {}) => timelineSentence(event(type, data));

describe("the timeline's wording for the code-fix path", () => {
  it("words every timeline type Aegis records for the code-fix path", () => {
    for (const type of ["APPROVED", "REJECTED", "SUBMITTED", "SUBMIT_FAILED", "ACCEPTED", "REFUSED", "QUESTION", "ANSWERED", "NOT_REPRODUCED", "PR_OPENED", "READY", "REWORK", "CHANGES_REQUESTED", "CANCEL_REQUESTED", "MERGED", "CLOSED", "FAILED", "ENVIRONMENT_ISSUE", "ENVIRONMENT_RESOLVED", "DEPLOYED", "POST_QA_FAILED", "RESOLVED"]) {
      const t = `CODE_FIX_${type}`;
      expect(codeEventKey(t), t).toBe(type);
      expect(say(t, {}), t).not.toBe(t.toLowerCase().replace(/_/g, " "));
    }
    expect(codeEventKey("CODE_WORK_DONE")).toBeNull();
  });

  it("words the four Oversight watch entries", () => {
    for (const [t, k] of [["STARTED", "WATCH_STARTED"], ["CLOSED", "WATCH_CLOSED"], ["REOPENED", "WATCH_REOPENED"], ["FLAGGED", "WATCH_FLAGGED"]]) {
      expect(codeEventKey(`OVERSIGHT_WATCH_${t}`)).toBe(k);
      expect(isCodeEvent(`OVERSIGHT_WATCH_${t}`)).toBe(true);
    }
    expect(say("OVERSIGHT_WATCH_STARTED", {})).toMatch(/Watch started/);
    expect(say("OVERSIGHT_WATCH_CLOSED", { checks: 7 })).toBe("The 7-day watch ended with no recurrence after 7 checks; the incident is closed");
    expect(say("OVERSIGHT_WATCH_REOPENED", { summary: "Same error at 10:00" })).toBe("The error came back during the 7-day watch; a new fix needs approval: Same error at 10:00");
    expect(say("OVERSIGHT_WATCH_FLAGGED", {})).toBe("The error came back again during the 7-day watch; a person must look into it");
  });

  it("words the approval, the answer, the change request and the cancel that Aegis records itself", () => {
    expect(say("CODE_FIX_APPROVED", { reason: "Right fix" })).toBe("A code fix was approved and sent to the SDLC service: Right fix");
    expect(say("CODE_FIX_REJECTED", { reason: "Not a code problem" })).toBe("The code fix was rejected; nothing was sent: Not a code problem");
    expect(say("CODE_FIX_ANSWERED")).toBe("The question was answered; work goes on");
    expect(say("CODE_FIX_CHANGES_REQUESTED", { text: "Handle an empty basket" })).toBe("Changes were asked for on the merge request: Handle an empty basket");
    expect(say("CODE_FIX_FAILED", { reason: "cancelled", detail: "Wrong approach" })).toBe("The code fix was cancelled: Wrong approach");
  });

  it("says what each service event means", () => {
    expect(say("CODE_FIX_ACCEPTED")).toMatch(/accepted the code fix; the SDLC planner starts/);
    expect(say("CODE_FIX_QUESTION", { question: "Which database?", reminder: false })).toBe("The SDLC service asked a question: Which database?");
    expect(say("CODE_FIX_QUESTION", { question: "Which database?", reminder: true })).toBe("The SDLC service is still waiting for an answer: Which database?");
    expect(say("CODE_FIX_NOT_REPRODUCED", { reason: "No such table in the tests" })).toBe(
      "Pre QA could not reproduce the problem: No such table in the tests; no code was changed",
    );
    expect(say("CODE_FIX_PR_OPENED", { pr_number: 42 })).toBe("A merge request was opened (#42)");
    expect(say("CODE_FIX_READY")).toBe("The checks passed on the merge request; a person reviews and merges it");
    expect(say("CODE_FIX_MERGED", { merged_by: "jane.doe" })).toBe("The merge request was merged by jane.doe; the deploy check and Post QA come next");
    expect(say("CODE_FIX_CLOSED")).toBe("The merge request was closed without merging; back to Decision");
  });

  it("says the round and the cause of a rework", () => {
    expect(say("CODE_FIX_REWORK", { round: 2, cause: "test_failures" })).toBe("Back to coding, round 2: the tests failed");
    expect(say("CODE_FIX_REWORK", { round: 3, cause: "review_blockers" })).toBe("Back to coding, round 3: the reviewer found blockers");
    expect(say("CODE_FIX_REWORK", { round: 2, cause: "scanner_blockers" })).toContain("a scanner found blockers");
    expect(say("CODE_FIX_REWORK", { round: 2, cause: "ci_red" })).toContain("CI failed");
    expect(say("CODE_FIX_REWORK", { round: 2, cause: "changes_requested" })).toContain("a person asked for changes");
    expect(say("CODE_FIX_REWORK", { round: 2, cause: "something_new" })).toContain("something new");
  });

  it("says why the service refused at intake, and why a fix failed", () => {
    expect(say("CODE_FIX_REFUSED", { reason: "approver_is_requester", detail: "same person" })).toBe(
      "The SDLC service refused the code fix: the approver and the requester are the same person",
    );
    expect(say("CODE_FIX_REFUSED", { reason: "new_reason", detail: "Something else" })).toBe("The SDLC service refused the code fix: Something else");
    expect(say("CODE_FIX_FAILED", { reason: "rounds_exhausted", detail: "3 rounds used" })).toBe("The code fix failed (the 3 rounds are used up): 3 rounds used");
    expect(say("CODE_FIX_FAILED", { reason: "no_answer", detail: "" })).toBe("The code fix failed (a question stayed unanswered)");
    expect(say("CODE_FIX_FAILED", { reason: "ci_timeout" })).toContain("CI gave no result in time");
  });

  it("takes the contract's own names for the events that cannot be mistaken for incident events", () => {
    expect(codeEventKey("code_fix_question")).toBe("QUESTION");
    expect(codeEventKey("CODE_FIX_PR_OPENED")).toBe("PR_OPENED");
    // CLOSED, DONE, FAILED and the like are the incident's own events unless prefixed
    expect(codeEventKey("CLOSED")).toBeNull();
    expect(say("CLOSED", { reason: "manual_fix" })).toBe("Closed: manual_fix");
    expect(codeEventKey("DETECTED")).toBeNull();
  });

  it("knows which entries belong to the code-fix path", () => {
    expect(isCodeEvent("CODE_CHANGE_NEEDED")).toBe(true);
    expect(isCodeEvent("code_fix_merged")).toBe(true);
    expect(isCodeEvent("VERIFY_STARTED")).toBe(false);
    // the existing wording of the code-change-needed note is untouched
    expect(say("CODE_CHANGE_NEEDED", { code_change: "Fix the total" })).toBe("Decision: a code fix is needed; it waits for approval: Fix the total");
  });

  it("labels every status of the work, and knows which end it", () => {
    expect(Object.keys(CODE_STATUS_LABELS)).toHaveLength(19);
    expect(CODE_STATUS_LABELS.NEEDS_INFO).toBe("Needs an answer");
    expect([...CODE_ENDED].sort()).toEqual(["CANCELLED", "CLOSED", "FAILED", "NOT_REPRODUCIBLE", "REJECTED", "RESOLVED", "SUBMIT_FAILED"]);
  });
});

describe("the timeline's wording for the v5 events", () => {
  it("says what Pre QA, the deploy check and Post QA found", () => {
    expect(say("CODE_FIX_ENVIRONMENT_ISSUE", { summary: "Database is down" })).toBe("Pre QA found an environment problem; a person needs to fix it: Database is down");
    expect(say("CODE_FIX_ENVIRONMENT_RESOLVED", { note: "Restarted it" })).toBe("A person confirmed the environment problem is fixed: Restarted it");
    expect(say("CODE_FIX_ENVIRONMENT_RESOLVED", { note: "" })).toBe("A person confirmed the environment problem is fixed");
    expect(say("CODE_FIX_DEPLOYED")).toBe("The fix was deployed; Post QA verifies it next");
    expect(say("CODE_FIX_POST_QA_FAILED", { details: "Still 500" })).toBe("Post QA could not verify the fix on the deployed app; back to coding: Still 500");
    expect(say("CODE_FIX_RESOLVED")).toBe("Post QA verified the fix on the deployed app; the 7-day watch starts");
    expect(isCodeEvent("CODE_FIX_DEPLOYED")).toBe(true);
  });
});

describe("the rules for the SDLC agents' models", () => {
  it("says a model that is not fit for coding cannot be used, and names the agent and the model", () => {
    const message = modelRuleMessage("MODEL_NOT_FIT_FOR_CODING", "SDLC Coder", "Local Qwen")!;
    expect(message).toContain("Local Qwen");
    expect(message).toContain("SDLC Coder");
    expect(message).toContain("fit for coding");
  });

  it("says the Reviewer must use a different model from the Coder", () => {
    const message = modelRuleMessage("REVIEWER_SAME_AS_CODER", "SDLC Reviewer", "Local Qwen")!;
    expect(message).toContain("SDLC Reviewer must use a different model from SDLC Coder");
  });

  it("says nothing about any other failure", () => {
    expect(modelRuleMessage("INTERNAL", "SDLC Coder", "Local Qwen")).toBeNull();
    expect(modelRuleMessage(undefined, "SDLC Coder", "Local Qwen")).toBeNull();
  });
});
