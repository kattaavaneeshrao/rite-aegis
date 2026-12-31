import { describe, expect, it } from "vitest";
import type { CodeWorkStatus } from "../api/types";
import { CODE_STATUS_LABELS } from "./wording";
import { appDownNote, FLOW_STEPS, flowProgress, reproducedOnOf, stepOf } from "./codeFlow";

const states = (status: CodeWorkStatus, stage?: string, endReason?: string) => flowProgress(status, stage, endReason).steps.map((s) => s.state);
const current = (status: CodeWorkStatus, stage?: string) => flowProgress(status, stage).steps.find((s) => s.state === "current")?.key;

describe("the v5 steps", () => {
  it("lists the lifecycle in order, ending with the 7-day watch", () => {
    expect(FLOW_STEPS.map((s) => s.label)).toEqual([
      "Pre QA", "Planner", "Coding", "Dev QA", "Security scan", "Code review", "PR", "Merged on GitHub", "Deploy check", "Post QA", "Resolved", "7-day watch",
    ]);
  });

  it("maps every status to a step and a label", () => {
    for (const status of Object.keys(CODE_STATUS_LABELS) as CodeWorkStatus[]) {
      expect(FLOW_STEPS.map((s) => s.key), status).toContain(stepOf(status));
      expect(CODE_STATUS_LABELS[status], status).toBeTruthy();
    }
  });

  it("puts each running status on its step", () => {
    expect(current("RECEIVED")).toBe("pre_qa");
    expect(current("ACCEPTED")).toBe("pre_qa");
    expect(current("PRE_QA")).toBe("pre_qa");
    expect(current("CODING")).toBe("planner");
    expect(current("CODING", "coder")).toBe("coding");
    expect(current("CODING", "tester")).toBe("dev_qa");
    expect(current("CODING", "scanner")).toBe("security");
    expect(current("CODING", "reviewer")).toBe("review");
    expect(current("NEEDS_INFO", "coder")).toBe("coding");
    expect(current("PR_OPEN")).toBe("pr");
    expect(current("DONE")).toBe("merged");
    expect(current("MERGED")).toBe("deploy");
    expect(current("DEPLOYING")).toBe("deploy");
    expect(current("POST_QA")).toBe("post_qa");
  });

  it("marks the steps before the current one done and the rest pending", () => {
    expect(states("PR_OPEN")).toEqual(["done", "done", "done", "done", "done", "done", "current", "pending", "pending", "pending", "pending", "pending"]);
  });

  it("finishes at Resolved and leaves the 7-day watch pending", () => {
    const s = states("RESOLVED");
    expect(s.slice(0, 11).every((x) => x === "done")).toBe(true);
    expect(s[11]).toBe("pending");
  });

  it("gives an environment issue and a non-reproducible problem their own states at Pre QA", () => {
    expect(flowProgress("ENVIRONMENT_ISSUE").branch).toBe("environment_issue");
    expect(states("ENVIRONMENT_ISSUE")[0]).toBe("attention");
    expect(flowProgress("NOT_REPRODUCIBLE").branch).toBe("not_reproducible");
    expect(states("NOT_REPRODUCIBLE")[0]).toBe("ended");
    expect(states("NOT_REPRODUCIBLE").slice(1).every((x) => x === "pending")).toBe(true);
  });

  it("ends a confirmed environment issue at Pre QA, and a closed pull request at the PR", () => {
    expect(flowProgress("CLOSED", null, "environment_resolved").branch).toBe("environment_fixed");
    expect(states("CLOSED", undefined, "environment_resolved")[0]).toBe("done");
    expect(states("CLOSED")[6]).toBe("ended");
    expect(states("FAILED", "reviewer")[5]).toBe("ended");
    expect(states("REJECTED")[0]).toBe("ended");
  });

  it("puts the 7-day watch at current, done or attention by the watch's status, only once resolved", () => {
    const w = (st: "watching" | "closed" | "reopened" | "flagged") => flowProgress("RESOLVED", null, null, st).steps[11]!.state;
    expect(w("watching")).toBe("current");
    expect(w("closed")).toBe("done");
    expect(w("reopened")).toBe("attention");
    expect(w("flagged")).toBe("attention");
    expect(flowProgress("RESOLVED", null, null, null).steps[11]!.state).toBe("pending");
    expect(flowProgress("POST_QA", null, null, "watching").steps[11]!.state).toBe("pending");
  });
});

describe("how Pre QA reproduced the problem", () => {
  it("says it in plain words only when the deployed app was down", () => {
    expect(appDownNote("sandbox (app down)")).toBe("The app was down, so Pre QA reproduced the problem by starting the same version in a sandbox.");
    expect(appDownNote("code (app down, not runnable)")).toMatch(/could not be started in a sandbox/);
    expect(appDownNote("deployed")).toBeNull();
    expect(appDownNote(null)).toBeNull();
    expect(appDownNote(42)).toBeNull();
  });

  it("reads it from the change summary", () => {
    expect(reproducedOnOf({ pre_qa: { reproduced_on: "sandbox (app down)" } })).toBe("sandbox (app down)");
    expect(reproducedOnOf({ plan: "x" })).toBeNull();
    expect(reproducedOnOf(null)).toBeNull();
  });

  it("reads it from Pre QA's step lines while the work runs", () => {
    const step = (stage: string, decision: string) => ({ stage, decision });
    expect(reproducedOnOf(null, [step("pre_qa", "app down: the same commit crashes the same way in the sandbox (code issue)")])).toBe("sandbox (app down)");
    expect(reproducedOnOf(null, [step("pre_qa", "app down: the same commit starts fine in the sandbox (environment issue)")])).toBe("sandbox (app down)");
    expect(reproducedOnOf(null, [step("pre_qa", "app down: the code could not be run in the sandbox (code-level pass)")])).toBe("code (app down, not runnable)");
    expect(reproducedOnOf(null, [step("planner", "app down: the same commit crashes the same way")])).toBeNull();
    expect(reproducedOnOf(null, [step("pre_qa", "work context read")])).toBeNull();
  });
});
