import { describe, expect, it } from "vitest";
import { AGENT, AGENT_KEYS, AGENT_NAMES, agentName, canonicalAgentKey, isSdlcAgent, NEEDS_CODING_MODEL, SDLC_AGENT_KEYS } from "./agents";

describe("the SDLC agents", () => {
  it("has the five SDLC v5 stages in the order they run, apart from the seven per-environment agents", () => {
    expect([...SDLC_AGENT_KEYS]).toEqual(["sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa"]);
    expect(SDLC_AGENT_KEYS.map((k) => AGENT_NAMES[k])).toEqual(["SDLC Pre QA", "SDLC Planner", "SDLC Coder", "SDLC Reviewer", "SDLC Post QA"]);
    expect([...AGENT_KEYS]).toHaveLength(7);
    for (const k of SDLC_AGENT_KEYS) expect((AGENT_KEYS as readonly string[]).includes(k)).toBe(false);
  });

  it("knows them by key, and names them like any other agent", () => {
    expect(isSdlcAgent("sdlc_coder")).toBe(true);
    expect(isSdlcAgent("planning")).toBe(false);
    expect(agentName("sdlc_reviewer")).toBe("SDLC Reviewer");
    expect(canonicalAgentKey("sdlc_qa")).toBe("sdlc_pre_qa");
    expect(agentName("sdlc_qa")).toBe("SDLC Pre QA");
  });

  it("asks a model fit for coding of Pre QA, the Planner, the Coder and Post QA, not of the Reviewer", () => {
    expect([...NEEDS_CODING_MODEL]).toEqual(["sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_post_qa"]);
  });
});

describe("the agents' keys and names", () => {
  it("lists the seven agents in flow order", () => {
    expect([...AGENT_KEYS]).toEqual(["detect", "diagnose", "planning", "verify", "oversight", "audit", "assistant"]);
    expect(AGENT_KEYS.map((k) => AGENT_NAMES[k])).toEqual([
      "Detect agent",
      "Diagnose agent",
      "Decision agent",
      "Verify agent",
      "Oversight agent",
      "Audit agent",
      "Assistant agent",
    ]);
    expect(AGENT.planning).toBe("planning");
  });

  it("maps legacy keys on old rows to the new ones and leaves current keys alone", () => {
    expect(canonicalAgentKey("detection")).toBe("detect");
    expect(canonicalAgentKey("solution")).toBe("diagnose");
    expect(canonicalAgentKey("remediation")).toBe("planning");
    expect(canonicalAgentKey("ai")).toBe("assistant");
    for (const k of AGENT_KEYS) expect(canonicalAgentKey(k)).toBe(k);
    expect(canonicalAgentKey("coding")).toBe("coding");
  });

  it("names a legacy key by its new name, and shows an unknown key as it is", () => {
    expect(agentName("remediation")).toBe("Decision agent");
    expect(agentName("verify")).toBe("Verify agent");
    expect(agentName("coding")).toBe("coding");
  });
});
