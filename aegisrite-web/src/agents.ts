/* The agents' keys and display names, in the one place the console reads them (Aegis v2 rename: detection -> detect,
   solution -> diagnose, remediation -> planning, ai -> assistant, plus the new verify and audit agents). Use these instead of string
   literals; the keys are what the backend's /agents/{key}/... paths and feature flags use. */

export const AGENT_KEYS = ["detect", "diagnose", "planning", "verify", "oversight", "audit", "assistant"] as const;
export type AgentKey = (typeof AGENT_KEYS)[number];

/** The keys by name, for the places that mean one agent: AGENT.planning instead of "planning". */
export const AGENT = { detect: "detect", diagnose: "diagnose", planning: "planning", verify: "verify", oversight: "oversight", audit: "audit", assistant: "assistant" } as const satisfies Record<AgentKey, AgentKey>;

/** The agents of the SDLC service (v5), which turns an approved code fix into a tested merge request, in the order they
    run. They have cards on the Agents page like the others, but are not per-environment agents (no stop in an
    environment's setup). */
export const SDLC_AGENT_KEYS = ["sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa"] as const;
export type SdlcAgentKey = (typeof SDLC_AGENT_KEYS)[number];

export const AGENT_NAMES: Record<AgentKey | SdlcAgentKey, string> = {
  detect: "Detect agent",
  diagnose: "Diagnose agent",
  planning: "Decision agent",
  verify: "Verify agent",
  oversight: "Oversight agent",
  audit: "Audit agent",
  assistant: "Assistant agent",
  sdlc_pre_qa: "SDLC Pre QA",
  sdlc_planner: "SDLC Planner",
  sdlc_coder: "SDLC Coder",
  sdlc_reviewer: "SDLC Reviewer",
  sdlc_post_qa: "SDLC Post QA",
};

/** Registry rows the console no longer shows: the planned external Coding agent, which the SDLC agents replaced. */
export const RETIRED_AGENT_KEYS: readonly string[] = ["coding"];

/** True for the SDLC agents. */
export const isSdlcAgent = (key: string): key is SdlcAgentKey => (SDLC_AGENT_KEYS as readonly string[]).includes(key);

/** The SDLC agents whose model must be marked fit for coding (the Reviewer's need not be, but must differ from the Coder's).
    The backend's app/core/agent_keys.py SDLC_CODING_AGENTS. */
export const NEEDS_CODING_MODEL: readonly SdlcAgentKey[] = ["sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_post_qa"];

/** "A, B, C and D": the names of the agents that need a model fit for coding, for the hints that say so. */
export const codingAgentNames = (joiner = "and"): string => {
  const names = NEEDS_CODING_MODEL.map((k) => AGENT_NAMES[k]);
  return `${names.slice(0, -1).join(", ")} ${joiner} ${names[names.length - 1]}`;
};

/** The old keys, which rows written before the rename (Decision.agent_key) may still carry. */
const LEGACY_KEYS: Record<string, AgentKey | SdlcAgentKey> = {
  detection: "detect",
  solution: "diagnose",
  remediation: "planning",
  ai: "assistant",
  // SDLC v5 split the QA stage: the old sdlc_qa row became sdlc_pre_qa.
  sdlc_qa: "sdlc_pre_qa",
};

/** A key as the current names know it: a legacy key maps to its new one; anything else comes back unchanged. */
export function canonicalAgentKey(key: string): string {
  return LEGACY_KEYS[key] ?? key;
}

/** A display name for any key, legacy or current; an unknown key is shown as it is. */
export function agentName(key: string): string {
  const k = canonicalAgentKey(key);
  return (AGENT_NAMES as Record<string, string>)[k] ?? key;
}
