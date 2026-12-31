import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import type { Solution } from "../api/types";
import { ConfidenceChip, confidenceWord, DiagnosisWhy, resolveLine, Why } from "./confidence";

describe("confidenceWord", () => {
  it("is High from 0.8, Medium from 0.5 and Low below", () => {
    expect([0.95, 0.8, 0.79, 0.5, 0.49, 0].map(confidenceWord)).toEqual(["High", "High", "Medium", "Medium", "Low", "Low"]);
  });
});

describe("ConfidenceChip", () => {
  it("shows the word and keeps the number in the tooltip", () => {
    render(<ConfidenceChip value={0.95} label="fit" />);
    expect(screen.getByText("High fit")).toBeTruthy();
    expect(screen.getByTitle("95%")).toBeTruthy();
  });
  it("shows nothing without a score", () => {
    const { container } = render(<ConfidenceChip value={null} />);
    expect(container.textContent).toBe("");
  });
});

describe("Why", () => {
  it("opens and closes its content", () => {
    render(<Why>the cited line</Why>);
    expect(screen.queryByText("the cited line")).toBeNull();
    fireEvent.click(screen.getByText("Why?"));
    expect(screen.getByText("the cited line")).toBeTruthy();
    fireEvent.click(screen.getByText("Why?"));
    expect(screen.queryByText("the cited line")).toBeNull();
  });
});

const lines = [{ time: "2026-11-12T10:00:00Z", line: "ORA-00001 unique constraint" }];

describe("resolveLine", () => {
  it("maps e1 to the first evidence line and leaves window lines unresolved", () => {
    expect(resolveLine("e1", lines)?.line).toContain("ORA-00001");
    expect(resolveLine("e2", lines)).toBeNull();
    expect(resolveLine("w1", lines)).toBeNull();
  });
});

describe("DiagnosisWhy", () => {
  const base = { citations: [], investigation: null, thin_evidence: false } as unknown as Solution;
  it("shows the cited lines and sources", () => {
    const s = {
      ...base,
      investigation: { timeline: [], tool_calls: [], likely_causes: [{ cause: "Duplicate key", evidence: ["e1", "w1"] }] },
      citations: [{ id: "c1", kind: "doc", ref: "KB-1", title: "Loader notes" }],
    } as Solution;
    render(<DiagnosisWhy s={s} i={{ diagnostic_pack: { evidence: lines } }} />);
    expect(screen.getByText("Duplicate key")).toBeTruthy();
    expect(screen.getByText(/ORA-00001/)).toBeTruthy();
    expect(screen.getByText(/not kept with this incident/)).toBeTruthy();
    expect(screen.getByText(/Loader notes/)).toBeTruthy();
  });
  it("says so when nothing was stored", () => {
    render(<DiagnosisWhy s={base} i={{ diagnostic_pack: {} }} />);
    expect(screen.getByText(/did not store the lines/)).toBeTruthy();
  });
});
