/* The SDLC v5 lifecycle of a code fix, as the steps the Code tab shows, and where a work item status puts it.
   Pre QA -> Planner -> Coding -> Dev QA -> Security scan -> Code review -> PR -> Merged on GitHub -> Deploy check
   -> Post QA -> Resolved -> 7-day watch. */
import type { CodeWatchStatus, CodeWorkStatus } from "../api/types";

export const FLOW_STEPS = [
  { key: "pre_qa", label: "Pre QA" },
  { key: "planner", label: "Planner" },
  { key: "coding", label: "Coding" },
  { key: "dev_qa", label: "Dev QA" },
  { key: "security", label: "Security scan" },
  { key: "review", label: "Code review" },
  { key: "pr", label: "PR" },
  { key: "merged", label: "Merged on GitHub" },
  { key: "deploy", label: "Deploy check" },
  { key: "post_qa", label: "Post QA" },
  { key: "resolved", label: "Resolved" },
  { key: "watch", label: "7-day watch" },
] as const;

export type FlowKey = (typeof FLOW_STEPS)[number]["key"];
export type FlowState = "done" | "current" | "pending" | "ended" | "attention";
/** A way the work item can end or wait that is not on the main line. */
export type FlowBranch = "environment_issue" | "environment_fixed" | "not_reproducible" | null;

const KEYS = FLOW_STEPS.map((s) => s.key) as FlowKey[];

/** The step a coding stage of the SDLC service belongs to (QA writes the failing test the Coder then fixes). */
const STAGE_STEP: Record<string, FlowKey> = {
  planner: "planner",
  qa: "coding",
  coder: "coding",
  tester: "dev_qa",
  scanner: "security",
  reviewer: "review",
  publisher: "pr",
};

/** The step a status is at (the one running, waiting, or where the work ended), or null when it is before the first. */
export function stepOf(status: CodeWorkStatus, stage?: string | null): FlowKey {
  const staged = stage ? STAGE_STEP[stage] : undefined;
  switch (status) {
    case "SUBMITTING":
    case "SUBMIT_FAILED":
    case "RECEIVED":
    case "ACCEPTED":
    case "REJECTED":
    case "PRE_QA":
    case "ENVIRONMENT_ISSUE":
    case "NOT_REPRODUCIBLE":
      return "pre_qa";
    case "CODING":
    case "NEEDS_INFO":
    case "FAILED":
    case "CANCELLED":
      return staged ?? "planner";
    case "PR_OPEN":
      return "pr";
    case "DONE":
    case "CLOSED":
      return "merged";
    case "MERGED":
    case "DEPLOYING":
      return "deploy";
    case "POST_QA":
      return "post_qa";
    case "RESOLVED":
      return "resolved";
  }
}

export interface FlowProgress {
  steps: { key: FlowKey; label: string; state: FlowState }[];
  branch: FlowBranch;
}

/** Every step with its state for a status. `stage` is the latest stage in the step log (refines CODING and NEEDS_INFO);
    `endReason` tells a closed work item that a person fixed the environment. */
export function flowProgress(status: CodeWorkStatus, stage?: string | null, endReason?: string | null, watch?: CodeWatchStatus | null): FlowProgress {
  let at = KEYS.indexOf(stepOf(status, stage));
  let branch: FlowBranch = null;
  let atState: FlowState = "current";
  switch (status) {
    case "ENVIRONMENT_ISSUE":
      branch = "environment_issue";
      atState = "attention";
      break;
    case "NOT_REPRODUCIBLE":
      branch = "not_reproducible";
      atState = "ended";
      break;
    case "CLOSED":
      if (endReason === "environment_resolved") {
        branch = "environment_fixed";
        at = 0;
        atState = "done";
      } else {
        // The pull request was closed without merging: the work ended at the PR.
        at = KEYS.indexOf("pr");
        atState = "ended";
      }
      break;
    case "SUBMIT_FAILED":
    case "REJECTED":
    case "FAILED":
    case "CANCELLED":
      atState = "ended";
      break;
    case "DONE":
      // The checks passed; GitHub's review is the next (and only) gate.
      at = KEYS.indexOf("merged");
      break;
    case "RESOLVED":
      atState = "done";
      break;
  }
  const done = atState === "done";
  const steps = FLOW_STEPS.map((s, n) => ({
    key: s.key,
    label: s.label,
    state: (n < at ? "done" : n === at ? atState : "pending") as FlowState,
  }));
  // Oversight's watch follows Resolved: it runs, closed the incident, or sent it back to a person.
  if (status === "RESOLVED" && watch) {
    const w = steps.find((x) => x.key === "watch")!;
    w.state = watch === "watching" ? "current" : watch === "closed" ? "done" : "attention";
  }
  // After a branch that ends the flow, the steps after the branch point stay pending, never "done".
  if (branch === "environment_fixed") steps.forEach((s, n) => (s.state = n === 0 && done ? "done" : "pending"));
  return { steps, branch };
}

/** One line for the branch the work item is on, or null on the main line. */
export const BRANCH_NOTE: Record<Exclude<FlowBranch, null>, string> = {
  environment_issue: "Pre QA reproduced the problem, but the environment is at fault, so no code is changed. A person fixes the environment and confirms it below.",
  environment_fixed: "A person confirmed the environment problem is fixed. The code fix ended here; no code was changed.",
  not_reproducible: "Pre QA could not reproduce the problem, so no code was changed and the work ended here.",
};

/** How Pre QA reproduced the problem, said in plain words. Only the cases where the deployed app was down have a note:
    on a live app there is nothing to explain. */
const APP_DOWN_NOTES: Record<string, string> = {
  "sandbox (app down)": "The app was down, so Pre QA reproduced the problem by starting the same version in a sandbox.",
  "code (app down, not runnable)": "The app was down and could not be started in a sandbox, so Pre QA worked from the error evidence and the code.",
};

export function appDownNote(reproducedOn: unknown): string | null {
  return typeof reproducedOn === "string" ? (APP_DOWN_NOTES[reproducedOn] ?? null) : null;
}

/** The `reproduced_on` of a code fix: the change summary of done and merged holds it (`pre_qa.reproduced_on`); while Pre QA is
    still running, its step lines say which way it went ("app down: ..."). */
export function reproducedOnOf(summary: Record<string, unknown> | null | undefined, steps: { stage: string; decision: string }[] = []): string | null {
  const pre = summary?.pre_qa;
  const fromSummary = pre && typeof pre === "object" ? (pre as Record<string, unknown>).reproduced_on : null;
  if (typeof fromSummary === "string") return fromSummary;
  const line = steps.filter((s) => s.stage === "pre_qa" && s.decision.startsWith("app down:")).at(-1)?.decision ?? "";
  if (/same commit crashes|starts fine/.test(line)) return "sandbox (app down)";
  if (/could not be run/.test(line)) return "code (app down, not runnable)";
  return null;
}
