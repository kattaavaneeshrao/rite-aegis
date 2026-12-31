import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { AuditBlock } from "../api/types";
import { AuditEntries, auditSentence } from "./auditTrail";

const block = (event_type: string, payload: Record<string, unknown> = {}, actor = "alice@rite.digital", actor_type: "user" | "system" | null = "user", reason: string | null = null): AuditBlock => ({
  id: `${event_type}-1`,
  sequence_number: 7,
  timestamp: "2026-11-12T10:00:00Z",
  event_type,
  actor,
  actor_type,
  target_type: "incident",
  target_id: "x",
  reason,
  payload,
  hash_version: 1,
  prev_hash: "a".repeat(64),
  block_hash: "b".repeat(64),
});

describe("auditSentence", () => {
  it("says who did what", () => {
    expect(auditSentence(block("CODE_FIX_APPROVED"))).toBe("Alice approved the code fix");
    expect(auditSentence(block("CODE_FIX_PR_OPENED", { pr_number: 1 }, "system:sdlc", "system"))).toBe("Aegis opened PR #1");
    expect(auditSentence(block("AI_FEEDBACK", { subject: "code_review", verdict: "down" }))).toBe("Alice gave the code review a thumbs down");
    expect(auditSentence(block("APPROVAL_DECIDED", { decision: "rejected" }))).toBe("Alice rejected the fix");
  });
  it("falls back to the event code in words", () => {
    expect(auditSentence(block("SOMETHING_NEW", {}, "", null))).toBe("Aegis: something new");
  });
});

describe("AuditEntries", () => {
  it("shows the raw code, hash and payload only when asked", () => {
    render(<AuditEntries blocks={[block("CODE_FIX_APPROVED", { by: "alice" }, "alice@rite.digital", "user", "Looks right")]} />);
    expect(screen.getByText("Alice approved the code fix")).toBeTruthy();
    expect(screen.getByText("Reason: Looks right")).toBeTruthy();
    expect(screen.queryByText("CODE_FIX_APPROVED")).toBeNull();
    fireEvent.click(screen.getByText("raw"));
    expect(screen.getByText("CODE_FIX_APPROVED")).toBeTruthy();
    expect(screen.getByText(/bbbbbbbb…bbbbbb/)).toBeTruthy();
    expect(screen.getByText(/"by": "alice"/)).toBeTruthy();
  });
});
