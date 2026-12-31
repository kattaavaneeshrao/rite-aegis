import { act, render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Typed } from "./Typed";

const ANSWER = "Two incidents are waiting for approval in the Dev environment of RiteSync.";

/** Runs animation frames 1/60 s apart, as the browser would, for `seconds`. */
function play(seconds: number) {
  act(() => {
    vi.advanceTimersByTime(seconds * 1000);
  });
}

describe("the answer after the stream ends", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["requestAnimationFrame", "cancelAnimationFrame", "performance"] });
  });
  afterEach(() => vi.useRealTimers());

  it("goes on being typed when the stored answer replaces the streamed one", () => {
    const { container, rerender } = render(<Typed text={ANSWER} live />);
    play(0.2);
    // The stream ends and the conversation is read back: the same text, no longer live.
    rerender(<Typed text={ANSWER} live={false} />);
    const typed = container.textContent ?? "";
    expect(typed.length).toBeLessThan(ANSWER.length);
    play(10);
    expect(container.textContent).toBe(ANSWER);
  });

  it("shows an answer that was never streamed here at once", () => {
    const { container } = render(<Typed text={ANSWER} live={false} />);
    expect(container.textContent).toBe(ANSWER);
  });

  it("shows another conversation's answer at once, not typed", () => {
    const { container, rerender } = render(<Typed text={ANSWER} live />);
    play(10);
    rerender(<Typed text="Nothing is waiting; all clear for Staging today." live={false} />);
    expect(container.textContent).toBe("Nothing is waiting; all clear for Staging today.");
  });
});
