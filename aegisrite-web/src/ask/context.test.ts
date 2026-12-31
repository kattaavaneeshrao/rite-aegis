import { describe, expect, it } from "vitest";
import { ASK_WIDTH, clampWidth } from "./context";

describe("Ask Aegis's width", () => {
  it("is at most half the window, so the page keeps the other half", () => {
    expect(clampWidth(1500, 1920)).toBe(960);
    expect(clampWidth(700, 1366)).toBe(683);
    expect(clampWidth(500, 1920)).toBe(500);
  });

  it("is never narrower than its minimum", () => {
    expect(clampWidth(100, 1920)).toBe(ASK_WIDTH.min);
    expect(clampWidth(500, 500)).toBe(ASK_WIDTH.min);
  });
});
