/* A thumbs up or down, with an optional one-line reason on a thumbs down. It is feedback only: it changes nothing
   about the incident. Where an answer can change the solution (Edit), that stays a separate button. */

import { useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { giveThumb, type Thumb, type ThumbSubject } from "../api/feedback";
import { useOverlays } from "../ui/overlays";

const SUBJECT_NAME: Record<ThumbSubject, string> = { diagnosis: "diagnosis", fix: "fix", code_review: "code review" };

function ThumbIcon({ down }: { down?: boolean }) {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" style={down ? { transform: "scaleY(-1)" } : undefined}>
      <path d="M7 10v12" />
      <path d="M15 5.9 14 10h5.8a2 2 0 0 1 1.9 2.5l-2.3 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.8a2 2 0 0 0 1.8-1.1L12 2a3.1 3.1 0 0 1 3 3.9Z" />
    </svg>
  );
}

export function Thumbs({ incidentId, subject, refId, hint }: { incidentId: string; subject: ThumbSubject; refId?: string; hint?: string }) {
  const { ask, toast } = useOverlays();
  const qc = useQueryClient();
  const [given, setGiven] = useState<Thumb | null>(null);
  const [busy, setBusy] = useState(false);
  const name = SUBJECT_NAME[subject];
  const send = async (verdict: Thumb) => {
    let reason: string | null = "";
    if (verdict === "down") {
      reason = await ask({ title: `What was wrong with the ${name}?`, reason: "One line (optional)", reasonOptional: true, ok: "Send", tone: "primary" });
      if (reason === null) return;
    }
    setBusy(true);
    try {
      await giveThumb(incidentId, { subject, verdict, ...(reason.trim() ? { reason: reason.trim() } : {}), ...(refId ? { ref: refId } : {}) });
      setGiven(verdict);
      toast("Thanks: your answer helps check the agents' accuracy.", "ok");
      void qc.invalidateQueries({ queryKey: ["incident", incidentId, "ai-feedback"] });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setBusy(false);
    }
  };
  return (
    <span className="thumbs" role="group" aria-label={`Was the ${name} right?`}>
      <span className="hint">{hint ?? `Was the ${name} right?`}</span>
      <button type="button" className={`btn btn--sm ${given === "up" ? "is-on" : ""}`} aria-label={`Thumbs up: the ${name} was right`} aria-pressed={given === "up"} disabled={busy} onClick={() => void send("up")}>
        <ThumbIcon />
      </button>
      <button type="button" className={`btn btn--sm ${given === "down" ? "is-on" : ""}`} aria-label={`Thumbs down: the ${name} was wrong`} aria-pressed={given === "down"} disabled={busy} onClick={() => void send("down")}>
        <ThumbIcon down />
      </button>
    </span>
  );
}
