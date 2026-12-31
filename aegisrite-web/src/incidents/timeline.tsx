/* The Timeline tab: only the key events by default, the rest under "Show details (N)", and People / Agents / System
   filter chips. What counts as key is a list of event types, so a test can state it. */

import { useState } from "react";
import type { IncidentEvent } from "../api/types";
import { stamp } from "../ui/kit";
import { displayName, timelineSentence } from "./wording";

export type Who = "people" | "agents" | "system";

/** Detected, diagnosed, decided, approved or rejected, the code fix's milestones, the watch and the close. */
const KEY_TYPES = new Set([
  "DETECTED",
  "CONFIRMED",
  "DIAGNOSE_COMPLETED",
  "SOLUTION_PROPOSED",
  "PLAN_PROPOSED",
  "CODE_CHANGE_NEEDED",
  "NO_PLAN",
  "HELD",
  "APPROVAL_DECIDED",
  "APPROVAL_EXPIRED",
  "ACTION_SUCCEEDED",
  "ACTION_FAILED",
  "VERIFY_PASSED",
  "VERIFY_FAILED",
  "FIX_RECORD_APPROVED",
  "FIX_RECORD_REJECTED",
  "CODE_FIX_APPROVED",
  "CODE_FIX_REJECTED",
  "CODE_FIX_SUBMITTED",
  "CODE_FIX_PR_OPENED",
  "CODE_FIX_READY",
  "CODE_FIX_MERGED",
  "CODE_FIX_DEPLOYED",
  "CODE_FIX_RESOLVED",
  "CODE_FIX_FAILED",
  "CODE_FIX_CLOSED",
  "OVERSIGHT_WATCH_STARTED",
  "OVERSIGHT_WATCH_CLOSED",
  "OVERSIGHT_WATCH_REOPENED",
  "OVERSIGHT_WATCH_FLAGGED",
  "RESOLVED",
  "CLOSED",
]);

/** A decision is key when it holds or asks for something; a Shadow "would have" note is a detail. */
export function isKeyEvent(e: Pick<IncidentEvent, "type" | "data">): boolean {
  const type = e.type.toUpperCase();
  if (type === "DECISION_RECORDED") return e.data.outcome !== "SHADOW";
  return KEY_TYPES.has(type);
}

const AGENT_TYPE = /^(DETECTED|DETECTION_|DIAGNOSE_|SOLUTION_|PLAN_|PLANNING_|CODE_CHANGE|NO_PLAN|REPLAN|VERIFY_|FIX_RECORD_DRAFTED|DECISION_|OVERSIGHT_|CODE_FIX_(?!APPROVED|REJECTED|ANSWERED|CANCEL))/;

/** People did it when a signed-in user is the actor; agents when it is an agent's or the SDLC service's step. */
export function whoOf(e: Pick<IncidentEvent, "type" | "actor_type">): Who {
  if (e.actor_type === "user") return "people";
  return AGENT_TYPE.test(e.type.toUpperCase()) ? "agents" : "system";
}

export const actorName = (e: Pick<IncidentEvent, "actor" | "actor_type">) => (e.actor_type === "user" ? displayName(e.actor) : "Aegis");

const WHO_LABEL: Record<Who, string> = { people: "People", agents: "Agents", system: "System" };

export function TimelineList({ events, tone }: { events: IncidentEvent[]; tone: (e: IncidentEvent) => string }) {
  const [filter, setFilter] = useState<Who[]>([]);
  const [details, setDetails] = useState(false);
  const shown = events.filter((e) => !filter.length || filter.includes(whoOf(e)));
  const hidden = shown.filter((e) => !isKeyEvent(e));
  const rows = details ? shown : shown.filter(isKeyEvent);
  const toggle = (w: Who) => setFilter((f) => (f.includes(w) ? f.filter((x) => x !== w) : [...f, w]));
  return (
    <>
      <div className="row" role="group" aria-label="Filter the timeline">
        {(Object.keys(WHO_LABEL) as Who[]).map((w) => (
          <button key={w} type="button" className={`chip chip--filter ${filter.includes(w) ? "is-on" : ""}`} aria-pressed={filter.includes(w)} onClick={() => toggle(w)}>
            {WHO_LABEL[w]}
          </button>
        ))}
        <span className="spacer" />
        {hidden.length > 0 && (
          <button type="button" className="btn btn--sm" aria-expanded={details} onClick={() => setDetails(!details)}>
            {details ? "Hide details" : `Show details (${hidden.length})`}
          </button>
        )}
      </div>
      {rows.length ? (
        <ul className="timeline">
          {rows.map((e) => (
            <li key={e.seq} className={isKeyEvent(e) ? "" : "timeline__detail"}>
              <time>{stamp(e.occurred_at)}</time>
              <i style={{ ["--tl" as string]: `var(--${tone(e)})` }} />
              <div>
                {timelineSentence(e)}
                <span className="who">{actorName(e)}</span>
              </div>
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted small">{shown.length ? "No key events yet. Show details to see everything." : "Nothing here for this filter."}</p>
      )}
    </>
  );
}
