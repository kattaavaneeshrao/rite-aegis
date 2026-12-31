/* Suggested faults, under Catalog: when an unknown fault is fixed and the fix holds (its fix record approved, or a code fix's
   7-day watch closed with no recurrence), Aegis fills in a known fault from it. An Admin approves one, which opens the rule
   form with those values to check and save, or rejects it. Nothing becomes a rule without a person. */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { decideFaultSuggestion, fetchFaultSuggestions, markFaultSuggestionAdopted, type FaultSuggestion, type FaultSuggestionStatus } from "../api/catalog";
import type { Priority, Tier } from "../api/types";
import { useHere } from "../console";
import { displayName } from "../incidents/wording";
import { useSession } from "../session";
import { Chip, EmptyState, Failed, Icon, Loading, Prio, Since, TierChip, type Tone } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { RuleEditor } from "./Catalog";

const STATUS_OPTIONS: { value: FaultSuggestionStatus; label: string }[] = [
  { value: "pending", label: "Waiting for a decision" },
  { value: "approved", label: "Approved, not saved yet" },
  { value: "adopted", label: "Saved as known faults" },
  { value: "rejected", label: "Rejected" },
];
const STATUS_CHIP: Record<FaultSuggestionStatus, [string, Tone]> = {
  pending: ["Waiting for a decision", "warn"],
  approved: ["Approved: save the rule", "info"],
  adopted: ["Saved as a known fault", "ok"],
  rejected: ["Rejected", "bad"],
};
const SOURCE_TEXT: Record<FaultSuggestion["source"], string> = {
  fix_record: "an action fixed it and its fix record was approved",
  watch: "a code fix held through its 7-day watch",
};

export function SuggestedFaults() {
  const { product } = useHere();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [status, setStatus] = useState<FaultSuggestionStatus>("pending");
  const [editing, setEditing] = useState<FaultSuggestion | null>(null);
  const q = useQuery({
    queryKey: ["fault-suggestions", product.key, status],
    queryFn: () => fetchFaultSuggestions(product.key, status),
    refetchInterval: 30_000,
  });
  const refresh = () => {
    void queries.invalidateQueries({ queryKey: ["fault-suggestions", product.key] });
    void queries.invalidateQueries({ queryKey: ["rules", product.key] });
  };

  const decide = async (s: FaultSuggestion, approve: boolean) => {
    const reason = await ask({
      title: approve ? `Approve "${s.draft.name}" as a known fault?` : `Reject "${s.draft.name}"?`,
      body: approve
        ? "The rule form opens next, filled in. Nothing is added until you save it there."
        : "It never becomes a known fault. The fix stays in the knowledge base.",
      reason: "Reason",
      ok: approve ? "Approve and open the form" : "Reject",
    });
    if (reason === null) return;
    try {
      const decided = await withFreshSignIn(() => decideFaultSuggestion(s.id, approve, reason));
      toast(approve ? "Approved. Check the values and save the rule." : "Rejected.", "ok");
      if (approve) setEditing(decided);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh();
    }
  };

  return (
    <div className="stack">
      <section className="panel">
        <div className="panel__head">
          <h2>
            <Icon name="bulb" /> Suggested faults for {product.name}
          </h2>
          {q.data && <span className="panel__meta">{q.data.length} shown</span>}
        </div>
        <p className="hint">
          When an unknown fault is fixed and the fix holds, Aegis fills in a known fault from it: its title, cause, component, the log pattern
          that recognises it and the fix that worked. Approve one to open the rule form with these values; it becomes a known fault when you save
          it there.
        </p>
        <div className="row">
          <label className="small" htmlFor="suggestion-status">
            Show
          </label>
          <select
            id="suggestion-status"
            className="ctl"
            style={{ maxWidth: 240 }}
            value={status}
            onChange={(e) => setStatus(e.target.value as FaultSuggestionStatus)}
          >
            {STATUS_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </div>
      </section>
      {editing && (
        <RuleEditor
          key={editing.id}
          rule={null}
          draft={{ code: editing.code, values: editing.draft, from: editing.incident_ref }}
          close={() => setEditing(null)}
          onSaved={async (code) => {
            try {
              await withFreshSignIn(() => markFaultSuggestionAdopted(editing.id, code));
            } finally {
              refresh();
            }
          }}
        />
      )}
      {q.isError ? (
        <Failed what="the suggested faults" error={q.error} />
      ) : !q.data ? (
        <Loading what="the suggested faults" />
      ) : !q.data.length ? (
        <EmptyState title="Nothing here.">
          {status === "pending"
            ? "When an unknown fault is fixed and the fix holds, a known fault drafted from it appears here."
            : "No suggested fault has this status."}
        </EmptyState>
      ) : (
        q.data.map((s) => <SuggestionCard key={s.id} s={s} admin={can.admin} decide={decide} open={() => setEditing(s)} />)
      )}
    </div>
  );
}

function SuggestionCard({
  s,
  admin,
  decide,
  open,
}: {
  s: FaultSuggestion;
  admin: boolean;
  decide: (s: FaultSuggestion, approve: boolean) => Promise<void>;
  open: () => void;
}) {
  const [label, tone] = STATUS_CHIP[s.status];
  const match = (s.draft.detection.match ?? {}) as { message_regex?: string; level?: string[]; component?: string[] };
  const fix = s.draft.action_plan.length
    ? s.draft.action_plan
        .map((step) => `${step.code} ${Object.entries(step.parameters).map(([k, v]) => `${k}=${v}`).join(" ")}`.trim())
        .join(" → ")
    : "No action to run: a person fixes it (Human)";
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <span className="mono">{s.rule_code ?? s.code}</span> {s.draft.name}
        </h2>
        <span className="spacer" />
        <Chip tone={tone}>{label}</Chip>
      </div>
      <div className="row small">
        <span>From</span>
        <Link className="id" to={`/incident/${s.incident_id}`}>
          {s.incident_ref}
        </Link>
        <span className="mono muted">{s.environment}</span>
        <span className="muted">· {SOURCE_TEXT[s.source]} ·</span>
        <Since iso={s.drafted_at} />
      </div>
      <table className="kv" style={{ marginTop: 8 }}>
        <tbody>
          <tr>
            <th scope="row">Cause</th>
            <td>{s.cause || "Not written"}</td>
          </tr>
          <tr>
            <th scope="row">How it was fixed</th>
            <td style={{ whiteSpace: "pre-wrap" }}>{s.resolution || "Not written"}</td>
          </tr>
          <tr>
            <th scope="row">Component</th>
            <td>{s.draft.component}</td>
          </tr>
          <tr>
            <th scope="row">Recognised by</th>
            <td>
              <span className="mono small">{match.message_regex ?? "-"}</span>
              <div className="small muted">
                {(match.level ?? []).join(", ") || "any level"}
                {match.component?.length ? ` · on ${match.component.join(", ")}` : ""}
              </div>
            </td>
          </tr>
          <tr>
            <th scope="row">Fix</th>
            <td>{fix}</td>
          </tr>
          <tr>
            <th scope="row">Handling</th>
            <td>
              <span className="row">
                <TierChip t={s.draft.default_tier as Tier} />
                <Prio p={s.draft.default_priority as Priority} />
              </span>
            </td>
          </tr>
        </tbody>
      </table>
      {!!s.sample_lines.length && (
        <details style={{ marginTop: 8 }}>
          <summary className="small">The log lines it was drafted from ({s.sample_lines.length})</summary>
          <pre className="mono small" style={{ whiteSpace: "pre-wrap" }}>
            {s.sample_lines.join("\n")}
          </pre>
        </details>
      )}
      {s.decided_by && (
        <p className="small muted">
          {s.status === "rejected" ? "Rejected" : "Approved"} by {displayName(s.decided_by)}
          {s.decision_reason ? `: ${s.decision_reason}` : ""}
          {s.rule_code ? ` · saved as ${s.rule_code}` : ""}
        </p>
      )}
      {admin && s.status === "pending" && (
        <div className="row" style={{ marginTop: 8 }}>
          <button className="btn btn--primary btn--sm" onClick={() => void decide(s, true)}>
            <Icon name="check" /> Approve
          </button>
          <button className="btn btn--sm" onClick={() => void decide(s, false)}>
            <Icon name="x" /> Reject
          </button>
        </div>
      )}
      {admin && s.status === "approved" && (
        <div className="row" style={{ marginTop: 8 }}>
          <button className="btn btn--primary btn--sm" onClick={open}>
            Open the filled-in rule form
          </button>
        </div>
      )}
    </section>
  );
}
