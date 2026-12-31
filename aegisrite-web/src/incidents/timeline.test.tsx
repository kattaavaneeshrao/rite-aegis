import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { IncidentEvent } from "../api/types";
import { isKeyEvent, TimelineList, whoOf } from "./timeline";

const ev = (seq: number, type: string, actor = "system:worker", actor_type: "user" | "system" = "system", data: Record<string, unknown> = {}): IncidentEvent => ({
  seq,
  type: type as IncidentEvent["type"],
  occurred_at: "2026-11-12T10:00:00Z",
  actor,
  actor_type,
  data,
});

describe("isKeyEvent", () => {
  it("keeps the milestones and drops the working steps", () => {
    expect(["DETECTED", "APPROVAL_DECIDED", "CODE_FIX_MERGED", "OVERSIGHT_WATCH_REOPENED", "CLOSED"].every((t) => isKeyEvent(ev(1, t)))).toBe(true);
    expect(["DIAGNOSE_STARTED", "ACTION_STARTED", "DETECTION_GROUPED", "CODE_FIX_ACCEPTED", "VERIFY_STARTED"].some((t) => isKeyEvent(ev(1, t)))).toBe(false);
  });
  it("treats a Shadow decision as a detail", () => {
    expect(isKeyEvent(ev(1, "DECISION_RECORDED", "x", "system", { outcome: "SHADOW" }))).toBe(false);
    expect(isKeyEvent(ev(1, "DECISION_RECORDED", "x", "system", { outcome: "NEEDS_APPROVAL" }))).toBe(true);
  });
});

describe("whoOf", () => {
  it("sorts into people, agents and system", () => {
    expect(whoOf(ev(1, "APPROVAL_DECIDED", "alice@rite.digital", "user"))).toBe("people");
    expect(whoOf(ev(1, "DIAGNOSE_COMPLETED"))).toBe("agents");
    expect(whoOf(ev(1, "CODE_FIX_PR_OPENED"))).toBe("agents");
    expect(whoOf(ev(1, "ACTION_STARTED"))).toBe("system");
  });
});

describe("TimelineList", () => {
  const events = [
    ev(1, "DETECTED", "system:detect", "system", { summary: "Loader stalled" }),
    ev(2, "DIAGNOSE_STARTED"),
    ev(3, "APPROVAL_DECIDED", "alice@rite.digital", "user", { decision: "approved", reason: "ok" }),
    ev(4, "ACTION_STARTED"),
  ];
  const tone = () => "brand";

  it("shows key events first and the rest under Show details", () => {
    render(<TimelineList events={events} tone={tone} />);
    expect(screen.getByText(/Detected: Loader stalled/)).toBeTruthy();
    expect(screen.queryByText(/Calling/)).toBeNull();
    fireEvent.click(screen.getByText("Show details (2)"));
    expect(screen.getByText(/Calling/)).toBeTruthy();
    expect(screen.getByText("Hide details")).toBeTruthy();
  });

  it("filters by who did it and names the person", () => {
    render(<TimelineList events={events} tone={tone} />);
    fireEvent.click(screen.getByText("People"));
    expect(screen.getByText("Alice")).toBeTruthy();
    expect(screen.queryByText(/Detected/)).toBeNull();
  });
});
