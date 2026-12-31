/* The Verify agent's panel on the incident page (Aegis v2): after the product reports success, Verify watches a quiet
   window and re-checks. It shows the state, the attempt, the window with a countdown, each check, and what happens next. */

import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import { fetchVerification } from "../api/incidents";
import type { Verification, VerificationCheck, VerificationCheckKind, VerificationCheckStatus, VerificationState } from "../api/types";
import { Chip, dur, Failed, Icon, stamp, type Tone } from "../ui/kit";
import { windowLabel } from "./wording";

const STATE_CHIP: Record<VerificationState, [string, Tone]> = {
  not_started: ["Not started", "neutral"],
  pending: ["Waiting to start", "info"],
  checking: ["Checking", "info"],
  verified: ["Verified", "ok"],
  failed: ["Failed", "bad"],
};

const CHECK_CHIP: Record<VerificationCheckStatus, [string, Tone]> = {
  ok: ["Passed", "ok"],
  failed: ["Failed", "bad"],
  not_applicable: ["Not applicable", "neutral"],
  pending: ["Waiting", "info"],
};

const KIND_LABEL: Record<VerificationCheckKind, string> = {
  rule_quiet: "Rule stayed quiet",
  probe: "Box answers",
  database: "Database in range",
};

/** Seconds left until `endsAt`, counting down once a second while `live`; null when there is no end time. */
function useSecondsLeft(endsAt: string | null, live: boolean): number | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!live || !endsAt) return;
    setNow(Date.now());
    const tick = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(tick);
  }, [live, endsAt]);
  if (!endsAt) return null;
  return Math.max(0, Math.ceil((new Date(endsAt).getTime() - now) / 1_000));
}

/** What happens next, in a sentence. */
function nextSentence(v: Verification): string | null {
  const verify = AGENT_NAMES.verify;
  switch (v.next) {
    case "resolved":
      return "The incident is resolved. A fix record is drafted for a person to review.";
    case "retry_diagnose":
      return `${AGENT_NAMES.diagnose} runs again with this failed attempt as context, then ${AGENT_NAMES.planning} makes a new plan (attempt 2 of 2).`;
    case "waiting_for_people":
      return `${verify} gave up after two attempts. A person needs to decide what to do.`;
    default:
      return v.state === "pending" || v.state === "checking" ? "The result is known when the window ends." : null;
  }
}

function CheckRow({ c }: { c: VerificationCheck }) {
  const [label, tone] = CHECK_CHIP[c.status] ?? [c.status, "neutral" as Tone];
  return (
    <tr>
      <td>
        <b>{c.name}</b>
        <span className="sub">{KIND_LABEL[c.kind] ?? c.kind}</span>
      </td>
      <td>
        <Chip tone={tone}>{label}</Chip>
      </td>
      <td className="small">{c.detail}</td>
    </tr>
  );
}

/** The panel for a verification already read. */
export function VerifyPanelView({ v }: { v: Verification }) {
  const checking = v.state === "checking";
  const left = useSecondsLeft(v.ends_at, checking);
  const [label, tone] = STATE_CHIP[v.state] ?? [v.state, "neutral" as Tone];
  const next = nextSentence(v);
  const flag = v.state === "failed" ? "panel--flag-warn" : "";
  const elapsed = left === null || !v.window_seconds ? 0 : Math.min(1, Math.max(0, 1 - left / v.window_seconds));
  return (
    <section className={`panel ${flag}`} aria-label="Verify">
      <div className="panel__head">
        <h2>
          <Icon name="shield" /> Verification
        </h2>
        <Chip tone={tone}>{label}</Chip>
        <span className="panel__meta">Attempt {v.attempt} of 2</span>
      </div>
      {v.attempt === 2 && (
        <p className="hint">The first check found the fault still there, so {AGENT_NAMES.diagnose} ran again. This is the last check.</p>
      )}
      <p className="small">
        {v.window_seconds > 0 ? `A ${windowLabel(v.window_seconds)} window` : "The window"}
        {v.started_at ? `, started ${stamp(v.started_at)}` : ""}
        {v.state === "pending" ? ": it starts once the product reports the action done." : ""}
        {v.finished_at ? `; finished ${stamp(v.finished_at)}` : v.ends_at && !checking ? `; ends ${stamp(v.ends_at)}` : ""}
      </p>
      {checking && left !== null && (
        <div>
          <div className="row small">
            <b className="mono">{left > 0 ? `${dur(left)} left` : "Finishing the last check…"}</b>
          </div>
          <div className="bar" role="progressbar" aria-label="Time in the window" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(elapsed * 100)}>
            <i style={{ width: `${elapsed * 100}%` }} />
          </div>
        </div>
      )}
      {v.checks.length > 0 ? (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">Check</th>
                <th scope="col">Result</th>
                <th scope="col">Detail</th>
              </tr>
            </thead>
            <tbody>
              {v.checks.map((c, n) => (
                <CheckRow key={`${c.kind}-${c.name}-${n}`} c={c} />
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="muted small">No checks yet.</p>
      )}
      {v.state === "verified" && (
        <div className="banner banner--ok">
          <Icon name="check" size={18} />
          <div className="banner__body">
            <b>The fix held.</b> The fault stayed away for the whole window.
          </div>
        </div>
      )}
      {v.state === "failed" && (
        <div className={`banner ${v.next === "waiting_for_people" ? "banner--bad" : "banner--warn"}`}>
          <Icon name="alert" size={18} />
          <div className="banner__body">
            <b>The fault is still there.</b> {next}
          </div>
        </div>
      )}
      {v.state !== "failed" && next && <p className="hint">{next}</p>}
    </section>
  );
}

/** Verify's panel for an incident: hidden until Verify has run, and polling every 10 s while it has work to do. */
export function VerifyPanel({ id, open }: { id: string; open: boolean }) {
  const q = useQuery({
    queryKey: ["incident", id, "verification"],
    queryFn: () => fetchVerification(id),
    // The window runs on the service; look again while it is pending or checking, while Diagnose is about to run again,
    // and, for an open incident that Verify has not reached yet, until it starts.
    refetchInterval: (query) => {
      const v = query.state.data;
      if (v === undefined) return false;
      if (v === null) return open ? 10_000 : false;
      return v.state === "pending" || v.state === "checking" || v.next === "retry_diagnose" ? 10_000 : false;
    },
  });
  if (q.isError) return <Failed what="the verification" error={q.error} />;
  if (!q.data) return null;
  return <VerifyPanelView v={q.data} />;
}
