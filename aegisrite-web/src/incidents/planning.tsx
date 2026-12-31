/* The Diagnose agent's scope and the Planning agent's rounds, as the incident page shows them (Aegis v2). */

import { ConfidenceChip } from "./confidence";
import { Link } from "react-router-dom";
import { AGENT_NAMES } from "../agents";
import type { Plan, SolutionScope } from "../api/types";
import { Chip, Icon, TierChip, stamp, type Tone } from "../ui/kit";
import { PLAN_KIND_LABELS, relationLabel } from "./wording";


/** What else the incident touches, and a note when the Decision didn't wait for Diagnose. */
export function DiagnosisScope({ scope, timedOut }: { scope?: SolutionScope | null; timedOut?: boolean }) {
  const boxes = scope?.affected_boxes ?? [];
  const related = scope?.related_incidents ?? [];
  const merge = scope?.suggested_merge ?? null;
  if (!timedOut && !boxes.length && !related.length && !merge) return null;
  const mergeWith = merge ? related.find((r) => r.incident_id === merge.incident_id) : undefined;
  return (
    <>
      {timedOut && (
        <div className="banner banner--warn">
          <Icon name="alert" size={18} />
          <div className="banner__body">
            {AGENT_NAMES.planning} went ahead before {AGENT_NAMES.diagnose} finished, so the plan may not use everything found here.
          </div>
        </div>
      )}
      {merge && (
        <div className="banner">
          <Icon name="info" size={18} />
          <div className="banner__body">
            <b>This may be the same problem as </b>
            <Link to={`/incident/${merge.incident_id}`}>{mergeWith?.title ?? "another incident"}</Link>. {merge.reason}{" "}
            <span className="hint">This is only a suggestion; nothing is merged.</span>
          </div>
        </div>
      )}
      {(boxes.length > 0 || related.length > 0) && (
        <div className="grid2">
          <div>
            <h3>Affected boxes</h3>
            {boxes.length ? (
              <ul className="bul small" style={{ marginTop: 6 }}>
                {boxes.map((b) => (
                  <li key={b.box_id}>
                    {b.name} <Chip>{b.kind}</Chip> <span className="hint">{relationLabel(b.relation)}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted" style={{ marginTop: 6 }}>
                None found on the map.
              </p>
            )}
          </div>
          <div>
            <h3>Related incidents</h3>
            {related.length ? (
              <ul className="bul small" style={{ marginTop: 6 }}>
                {related.map((r) => (
                  <li key={r.incident_id}>
                    <Link to={`/incident/${r.incident_id}`}>{r.title}</Link> <Chip>{r.status.toLowerCase().replace(/_/g, " ")}</Chip>
                    {r.component && <span className="mono muted"> {r.component}</span>}
                    <span className="hint"> · {r.reason}</span>
                  </li>
                ))}
              </ul>
            ) : (
              <p className="muted" style={{ marginTop: 6 }}>
                None open.
              </p>
            )}
          </div>
        </div>
      )}
    </>
  );
}

const KIND_TONE: Record<string, Tone> = { action_plan: "ai", code_change_needed: "warn", no_plan: "neutral" };

/** One round of Planning: its latest proposal, and the proposals made earlier in the same round, oldest first. */
export interface PlanRound {
  round: number;
  latest: Plan;
  earlier: Plan[];
}

/**
 * The service lists every proposal, and a round can hold several (a quiet-window re-check, a manual repropose). Each
 * round shows once, as its latest proposal, with the others kept as that round's history. Newest round first.
 */
export function groupRounds(plans: Plan[]): PlanRound[] {
  const byRound = new Map<number, Plan[]>();
  plans.forEach((p) => byRound.set(p.round, [...(byRound.get(p.round) ?? []), p]));
  return [...byRound.entries()]
    .map(([round, all]) => {
      // Oldest first by decision order; the sort is stable, so the service's order settles any tie.
      const ordered = [...all].sort((a, b) => a.decision_seq - b.decision_seq);
      return { round, latest: ordered[ordered.length - 1]!, earlier: ordered.slice(0, -1) };
    })
    .sort((a, b) => b.round - a.round);
}

function ProposalHead({ p, label }: { p: Plan; label: string }) {
  const kind = p.plan_kind ?? "action_plan";
  return (
    <div className="row">
      <b>{label}</b>
      <Chip tone={KIND_TONE[kind]}>{PLAN_KIND_LABELS[kind]}</Chip>
      {p.tier && <TierChip t={p.tier} />}
      <ConfidenceChip value={p.fit_score} label="fit" />
      {p.created_at && <span className="panel__meta">{stamp(p.created_at)}</span>}
    </div>
  );
}

function RoundBody({ p, name }: { p: Plan; name: (code: string) => string }) {
  const kind = p.plan_kind ?? "action_plan";
  if (kind === "code_change_needed")
    return (
      <>
        <p className="small">
          <b>Aegis can't fix this with an action.</b> A change to the product's code is needed. Nothing runs until someone makes it.
        </p>
        {p.code_change && <p className="inset small">{p.code_change}</p>}
      </>
    );
  if (kind === "no_plan")
    return <p className="small">No plan: {p.no_plan_reason ?? "no reason given"}. A person decides what to do.</p>;
  return p.steps?.length ? (
    <ol className="ord small">
      {p.steps.map((st, n) => (
        <li key={`${st.code}-${n}`}>
          <span>
            <span className="mono">{st.code}</span> {st.name || name(st.code)}
            {st.preview ? `: ${st.preview}` : ""}
          </span>
        </li>
      ))}
    </ol>
  ) : (
    <p className="muted small">No steps listed.</p>
  );
}

/** A round in full: its latest proposal, and the earlier proposals of that round tucked below. */
function RoundCard({ r, name }: { r: PlanRound; name: (code: string) => string }) {
  const { latest, earlier } = r;
  return (
    <div>
      <ProposalHead p={latest} label={`Round ${r.round}`} />
      {latest.instruction && <Instruction text={latest.instruction} />}
      <RoundBody p={latest} name={name} />
      {earlier.length > 0 && (
        <details>
          <summary className="small" style={{ cursor: "pointer", color: "var(--brand)" }}>
            Earlier proposals in this round ({earlier.length})
          </summary>
          <ul className="bul" style={{ marginTop: 8 }}>
            {earlier.map((p) => (
              <li key={p.decision_id}>
                <ProposalHead p={p} label={`Proposal ${p.decision_seq}`} />
                <RoundBody p={p} name={name} />
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/**
 * The newest round in full, the earlier rounds below it, each round once. `exhausted`: Planning stopped after its last
 * round, `maxRounds` being the PLANNING_ROUNDS_EXHAUSTED event's `max_rounds`.
 */
export function PlanningPanel({
  plans,
  waitingForCodeFix,
  exhausted,
  maxRounds,
  name,
}: {
  plans: Plan[];
  waitingForCodeFix?: boolean;
  exhausted?: boolean;
  maxRounds?: number | null;
  name: (code: string) => string;
}) {
  if (!plans.length && !waitingForCodeFix) return null;
  const [latest, ...earlier] = groupRounds(plans);
  const rounds = latest ? earlier.length + 1 : 0;
  return (
    <section className={`panel ${waitingForCodeFix || exhausted ? "panel--flag-warn" : ""}`}>
      <div className="panel__head">
        <h2>
          <Icon name="gavel" /> Decision
        </h2>
        {rounds > 1 && <span className="panel__meta">{rounds} rounds</span>}
      </div>
      {waitingForCodeFix && (
        <div className="banner banner--warn">
          <Icon name="alert" size={18} />
          <div className="banner__body">Waiting for a code fix. {AGENT_NAMES.planning} found no action that fixes this.</div>
        </div>
      )}
      {exhausted && (
        <div className="banner banner--warn">
          <Icon name="alert" size={18} />
          <div className="banner__body">
            {AGENT_NAMES.planning} stopped after {maxRounds ? `${maxRounds} rounds` : "its last round"}. It makes no more plans on its own:
            someone needs to take it from here.
          </div>
        </div>
      )}
      {latest && <RoundCard r={latest} name={name} />}
      {earlier.length > 0 && (
        <details>
          <summary className="small" style={{ cursor: "pointer", color: "var(--brand)" }}>
            Earlier rounds
          </summary>
          <ul className="bul" style={{ marginTop: 8 }}>
            {earlier.map((r) => (
              <li key={r.round}>
                <RoundCard r={r} name={name} />
              </li>
            ))}
          </ul>
        </details>
      )}
    </section>
  );
}

function Instruction({ text }: { text: string }) {
  return (
    <>
      <span className="hint">Instruction for the Decision agent</span>
      <blockquote className="quote">{text}</blockquote>
    </>
  );
}
