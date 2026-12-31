/* The Audit tab: every ledger block about the incident as one plain sentence with who and when, and a "raw" toggle
   with the event code, the hash and the payload. The hash-chain check sits at the top. */

import { useState } from "react";
import { api } from "../api/client";
import type { AuditBlock, AuditVerification } from "../api/types";
import { Chip, Icon, stamp } from "../ui/kit";
import { displayName } from "./wording";

/** "Alice" for a signed-in user, "Aegis" for the system (or an old block that recorded nobody). */
export function auditActor(b: Pick<AuditBlock, "actor" | "actor_type">): string {
  return b.actor && b.actor_type === "user" ? displayName(b.actor) : "Aegis";
}

const str = (v: unknown) => (typeof v === "string" && v.trim() ? v.trim() : null);
const prOf = (p: Record<string, unknown>) => {
  const n = p.pr_number ?? p.number;
  return typeof n === "number" || (typeof n === "string" && n) ? `PR #${n}` : "a pull request";
};
const SUBJECT: Record<string, string> = { diagnosis: "the diagnosis", fix: "the fix", code_review: "the code review" };

type Say = (who: string, b: AuditBlock) => string;
const SENTENCES: Record<string, Say> = {
  INCIDENT_DETECTED: (w) => `${w} detected the incident`,
  INCIDENT_CONFIRMED: (w) => `${w} confirmed it is a real fault`,
  INCIDENT_CLOSED: (w, b) => `${w} closed the incident${str(b.reason) ? `: ${str(b.reason)}` : ""}`,
  INCIDENT_RESOLVED: (w) => `${w} marked the incident resolved`,
  INCIDENT_HELD: (w) => `${w} held the incident`,
  INCIDENT_RELEASED: (w) => `${w} released the hold`,
  INCIDENT_ROUTED: (w, b) => `${w} routed it to ${str(b.payload.owner) ?? "its owner"}`,
  APPROVAL_REQUESTED: (w) => `${w} asked for approval of the fix`,
  APPROVAL_DECIDED: (w, b) => `${w} ${b.payload.decision === "rejected" ? "rejected" : "approved"} the fix`,
  APPROVAL_ESCALATED: (w) => `${w} flagged that nobody has decided yet`,
  APPROVAL_EXPIRED: (w) => `${w} let the approval expire`,
  APPROVAL_CANCELLED: (w) => `${w} cancelled the approval`,
  ACTION_STARTED: (w, b) => `${w} started ${str(b.payload.action_code) ?? "the action"}`,
  ACTION_SUCCEEDED: (w, b) => `${w} ran ${str(b.payload.action_code) ?? "the action"} successfully`,
  ACTION_FAILED: (w, b) => `${w} could not run ${str(b.payload.action_code) ?? "the action"}`,
  CODE_FIX_APPROVED: (w) => `${w} approved the code fix`,
  CODE_FIX_REJECTED: (w) => `${w} rejected the code fix`,
  CODE_FIX_SUBMITTED: (w) => `${w} sent the code fix to the SDLC service`,
  CODE_FIX_PR_OPENED: (w, b) => `${w} opened ${prOf(b.payload)}`,
  CODE_FIX_MERGED: (w, b) => `${w} saw ${prOf(b.payload)} merged`,
  CODE_FIX_RESOLVED: (w) => `${w} verified the code fix`,
  OVERSIGHT_WATCH_STARTED: (w) => `${w} started watching the fix`,
  OVERSIGHT_WATCH_CLOSED: (w) => `${w} closed the watch: the error stayed away`,
  OVERSIGHT_WATCH_REOPENED: (w) => `${w} reopened the incident: the error came back`,
  SOLUTION_FEEDBACK: (w, b) => `${w} ${b.payload.verdict === "accept" ? "accepted" : b.payload.verdict === "reject" ? "rejected" : "edited"} the diagnosis`,
  AI_FEEDBACK: (w, b) => `${w} gave ${SUBJECT[String(b.payload.subject)] ?? "an answer"} a thumbs ${b.payload.verdict === "down" ? "down" : "up"}`,
};

/** One ledger block as a sentence. An event the page does not know reads as its code in words. */
export function auditSentence(b: AuditBlock): string {
  const who = auditActor(b);
  const say = SENTENCES[b.event_type.toUpperCase()];
  if (say) return say(who, b);
  return `${who}: ${b.event_type.toLowerCase().replace(/_/g, " ")}`;
}

const short = (h: string | null) => (h ? `${h.slice(0, 10)}…` : "");
const shortHash = (h: string) => `${h.slice(0, 8)}…${h.slice(-6)}`;

export function ChainCheck() {
  const [result, setResult] = useState<AuditVerification | { error: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const check = async () => {
    setBusy(true);
    try {
      setResult(await api<AuditVerification>("/api/v1/audit/verify"));
    } catch (err) {
      setResult({ error: err instanceof Error ? err.message : String(err) });
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="row">
      {result && "error" in result && <Chip tone="warn">Could not check: {result.error}</Chip>}
      {result && "valid" in result && (result.valid ? (
        <Chip tone="ok">
          <Icon name="check" size={12} /> Chain verified · {result.total_blocks} blocks · tip {short(result.tip_hash)}
        </Chip>
      ) : (
        <Chip tone="critical">
          <Icon name="octagon" size={12} /> Chain broken at block {result.corrupted_sequence}: {result.verification_message}
        </Chip>
      ))}
      <button className="btn btn--sm" onClick={() => void check()} disabled={busy}>
        <Icon name="shield" /> {busy ? "Verifying…" : "Verify the chain"}
      </button>
    </div>
  );
}

export function AuditEntries({ blocks }: { blocks: AuditBlock[] }) {
  const [raw, setRaw] = useState<string | null>(null);
  if (!blocks.length) return <p className="muted small">Nothing has been recorded for this incident yet.</p>;
  return (
    <ul className="audit-list">
      {blocks.map((b) => (
        <li key={b.id}>
          <div className="row">
            <span>{auditSentence(b)}</span>
            <span className="spacer" />
            <span className="muted small">
              {auditActor(b)} · {stamp(b.timestamp)}
            </span>
            <button type="button" className="btn btn--sm" aria-expanded={raw === b.id} onClick={() => setRaw(raw === b.id ? null : b.id)}>
              raw
            </button>
          </div>
          {b.reason && <p className="hint">Reason: {b.reason}</p>}
          {raw === b.id && (
            <div className="inset small" aria-label="Raw ledger block">
              <div>
                <span className="k">Event</span> <span className="mono">{b.event_type}</span> · block {b.sequence_number}
              </div>
              <div className="mono" title={`previous ${b.prev_hash}`}>
                hash {shortHash(b.block_hash)} · previous {shortHash(b.prev_hash)}
              </div>
              <pre className="code">{JSON.stringify(b.payload, null, 2)}</pre>
            </div>
          )}
        </li>
      ))}
    </ul>
  );
}
