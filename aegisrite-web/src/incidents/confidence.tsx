/* Confidence in words, and the "Why?" link on an AI claim. A number never stands alone: the word is shown and the
   number sits in a tooltip. "Why?" opens what the claim cited (evidence lines, sources, the gate's reason). */

import { useState, type ReactNode } from "react";
import type { Decision, EvidenceLine, Incident, Solution } from "../api/types";
import { Chip, stamp } from "../ui/kit";
import { componentDown, isUnknownFault } from "./wording";

export type ConfidenceWord = "High" | "Medium" | "Low";

/** 0.8 and above is High, 0.5 and above Medium, below that Low. */
export function confidenceWord(value: number): ConfidenceWord {
  return value >= 0.8 ? "High" : value >= 0.5 ? "Medium" : "Low";
}

const TONE = { High: "ok", Medium: "warn", Low: "bad" } as const;

/** "High confidence", with "95%" as the tooltip. `label` replaces the word "confidence" ("fit"). Nothing for a missing score. */
export function ConfidenceChip({ value, label = "confidence" }: { value: number | null | undefined; label?: string }) {
  if (value == null) return null;
  const word = confidenceWord(value);
  return (
    <span title={`${Math.round(value * 100)}%`}>
      <Chip tone={TONE[word]}>
        {word} {label}
      </Chip>
    </span>
  );
}

/** A "Why?" button that opens its content under it. */
export function Why({ children, label = "Why?" }: { children: ReactNode; label?: string }) {
  const [open, setOpen] = useState(false);
  return (
    <span className="why">
      <button type="button" className="why__btn" aria-expanded={open} onClick={() => setOpen(!open)}>
        {label}
      </button>
      {open && (
        <span className="why__body inset small" role="region" aria-label="Evidence behind this">
          {children}
        </span>
      )}
    </span>
  );
}

/** The incident's stored evidence lines, redacted as they were stored. */
export function packLines(i: Pick<Incident, "diagnostic_pack">): EvidenceLine[] {
  const raw = (i.diagnostic_pack as { evidence?: unknown } | null)?.evidence;
  return Array.isArray(raw) ? (raw as EvidenceLine[]) : [];
}

/** "e3" is the third evidence line. Window lines ("w2") were read from the log at the time and are not kept. */
export function resolveLine(id: string, lines: EvidenceLine[]): EvidenceLine | null {
  const m = /^e(\d+)$/.exec(id.trim());
  return m ? (lines[Number(m[1]) - 1] ?? null) : null;
}

export function Line({ id, line }: { id: string; line: EvidenceLine | null }) {
  return (
    <li>
      <span className="mono">{id}</span>{" "}
      {line ? (
        <>
          <span className="muted">{stamp(line.time)}</span> <span className="mono">{line.line}</span>
        </>
      ) : (
        <span className="muted">not kept with this incident</span>
      )}
    </li>
  );
}

/** What the diagnosis cited: the lines behind each likely cause, then the knowledge sources. */
export function DiagnosisWhy({ s, i }: { s: Solution; i: Pick<Incident, "diagnostic_pack"> }) {
  const lines = packLines(i);
  const causes = s.investigation?.likely_causes ?? [];
  if (!causes.length && !s.citations.length)
    return <span>This version did not store the lines or sources it relied on{s.thin_evidence ? " (it was marked thin evidence)" : ""}. Newer versions keep them.</span>;
  return (
    <span className="stack">
      {causes.map((c) => (
        <span key={c.cause}>
          <b>{c.cause}</b>
          <ul className="bul">
            {c.evidence.map((id) => (
              <Line key={id} id={id} line={resolveLine(id, lines)} />
            ))}
          </ul>
        </span>
      ))}
      {s.citations.length > 0 && (
        <span>
          <b>Sources</b>
          <ul className="bul">
            {s.citations.map((c) => (
              <li key={c.id}>
                [{c.ref}] {c.title}
                {c.content ? <span className="muted"> {c.content.slice(0, 240)}</span> : null}
              </li>
            ))}
          </ul>
        </span>
      )}
    </span>
  );
}

/** What the classification rests on: the Detect agent's reasoning and the first evidence lines. */
export function ClassificationWhy({ i }: { i: Pick<Incident, "diagnostic_pack" | "reasoning" | "rule_id" | "classification"> }) {
  const lines = packLines(i).slice(0, 5);
  return (
    <span className="stack">
      <span>{i.reasoning ?? (componentDown(i) ? "It stopped answering its probe." : isUnknownFault(i) ? "No known fault describes it." : `It matches known fault ${i.rule_id}.`)}</span>
      {lines.length > 0 && (
        <ul className="bul">
          {lines.map((l, n) => (
            <Line key={n} id={`e${n + 1}`} line={l} />
          ))}
        </ul>
      )}
    </span>
  );
}

/** Why the gate decided as it did: its check, reason and what the Planning agent said about the fit. */
export function DecisionWhy({ d }: { d: Pick<Decision, "check_no" | "reason" | "policy_version" | "fit"> }) {
  return (
    <span className="stack">
      <span>
        Check {d.check_no} of policy {d.policy_version}: {d.reason}
      </span>
      {d.fit?.reasoning && <span>{d.fit.reasoning}</span>}
      {d.fit?.concerns?.map((c) => (
        <span key={c} className="muted">
          Concern: {c}
        </span>
      ))}
    </span>
  );
}
