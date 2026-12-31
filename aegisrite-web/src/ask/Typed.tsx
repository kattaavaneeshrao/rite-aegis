/* The answer as it streams in, typed one character at a time. A fast model (Groq) sends it in bursts quicker than
   anyone reads; this shows it at a steady pace instead, speeding up only to keep from falling far behind, and
   finishes the text after the model has, even once the stream has ended and the stored answer has replaced it.
   With reduced motion asked for, it shows the text at once. */

import { useEffect, useRef, useState } from "react";
import { Markdown } from "./Markdown";

// Characters a second at the steady pace, and how much faster for each character still waiting: about 6 s for a
// typical 500-character answer that arrived all at once, and 15 s at most for a very long one.
export const STEADY_CPS = 50;
export const CATCH_UP = 0.15;

/** How many characters to show after `seconds`, from `shown` towards `target`. */
export function nextShown(shown: number, target: number, seconds: number, carry: number): [number, number] {
  if (shown >= target) return [target, 0];
  const budget = carry + (STEADY_CPS + (target - shown) * CATCH_UP) * seconds;
  const step = Math.floor(budget);
  return [Math.min(target, shown + step), budget - step];
}

const reducedMotion = () => typeof window !== "undefined" && !!window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

export function Typed({ text, live, error }: { text: string; live: boolean; error?: boolean }) {
  // An answer that was typed here goes on being typed after the stream ends, when the stored answer replaces it
  // and `live` goes false; one that is unrelated to what was shown (another conversation opened) shows at once.
  const typing = useRef(false);
  const seen = useRef("");
  if (live) typing.current = true;
  else if (!text.startsWith(seen.current.slice(0, 24))) typing.current = false;
  seen.current = text;

  const instant = !typing.current || reducedMotion();
  const [shown, setShown] = useState(instant ? text.length : 0);
  const at = useRef(shown);
  const target = useRef(text.length);
  target.current = text.length;

  useEffect(() => {
    if (instant || reducedMotion()) {
      at.current = target.current;
      setShown(target.current);
      return;
    }
    if (at.current >= target.current) return;
    let frame = 0;
    let last = performance.now();
    let carry = 0;
    const tick = (now: number) => {
      const [next, rest] = nextShown(at.current, target.current, (now - last) / 1000, carry);
      last = now;
      carry = rest;
      if (next !== at.current) {
        at.current = next;
        setShown(next);
      }
      if (at.current < target.current) frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
    return () => cancelAnimationFrame(frame);
  }, [text, instant]);

  // An error is said plainly; an answer is formatted.
  if (error) return <p className="msg__error">{text}</p>;
  return <Markdown text={text.slice(0, shown)} />;
}
