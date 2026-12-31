import { describe, expect, it } from "vitest";
import { CATCH_UP, nextShown, STEADY_CPS } from "./Typed";

/** Seconds to reveal `length` characters that are all already there, a frame at a time. */
function secondsFor(length: number): number {
  let shown = 0;
  let carry = 0;
  let frames = 0;
  while (shown < length && frames < 100_000) {
    [shown, carry] = nextShown(shown, length, 1 / 60, carry);
    frames += 1;
  }
  return frames / 60;
}

describe("the answer's reading pace", () => {
  it("shows a short answer at a steady pace, not all at once", () => {
    const t = secondsFor(60);
    expect(t).toBeGreaterThan(0.8);
    expect(t).toBeLessThan(2);
  });

  it("finishes a typical answer that arrived at once in a few seconds", () => {
    const t = secondsFor(500);
    expect(t).toBeGreaterThan(4);
    expect(t).toBeLessThan(8);
  });

  it("speeds up to keep from falling far behind a long one", () => {
    expect(secondsFor(3000)).toBeLessThan(17);
  });

  it("never goes past what has arrived, and stops there", () => {
    expect(nextShown(10, 12, 5, 0)).toEqual([12, expect.any(Number)]);
    expect(nextShown(12, 12, 1, 0.5)).toEqual([12, 0]);
    expect(STEADY_CPS).toBeGreaterThan(0);
    expect(CATCH_UP).toBeGreaterThan(0);
  });
});
