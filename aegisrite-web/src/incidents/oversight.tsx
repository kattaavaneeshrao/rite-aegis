/* Oversight on the incident page and the words the Oversight page shares: the verdict chips, who made a decision, and
   the small "Oversight" line that lists the reviews of this incident's decisions. */

import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { agentName } from "../agents";
import { fetchOversightReviews } from "../api/oversight";
import type { OversightDecisionKind, OversightReview, OversightVerdict } from "../api/types";
import { Chip, Since, type Tone } from "../ui/kit";

export const VERDICT_CHIP: Record<OversightVerdict, [string, Tone]> = {
  ok: ["OK", "ok"],
  concern: ["Concern", "warn"],
  serious: ["Serious", "bad"],
};

export const VerdictChip = ({ v }: { v: OversightVerdict }) => {
  const [label, tone] = VERDICT_CHIP[v] ?? [v, "neutral" as Tone];
  return <Chip tone={tone}>{label}</Chip>;
};

/** Who made the decision: an agent by its console name, the decision gate, or a person. */
export function deciderName(agent: string): string {
  if (agent === "gate") return "Decision gate";
  if (agent === "person") return "A person";
  return agentName(agent);
}

export const KIND_LABELS: Record<OversightDecisionKind, string> = {
  detection: "detection",
  diagnosis: "diagnosis",
  plan: "plan",
  gate: "gate decision",
  approval: "approval",
  rejection: "rejection",
  verify: "verification",
  other: "decision",
};

/** What the reviews of one incident's decisions said; nothing is drawn when there are none. */
export function OversightLine({ incidentId }: { incidentId: string }) {
  const q = useQuery({
    queryKey: ["oversight", "incident", incidentId],
    queryFn: () => fetchOversightReviews({ incident_id: incidentId, limit: 50 }),
    refetchInterval: 30_000,
  });
  const reviews = q.data;
  if (!reviews?.length) return null;
  const worst = (r: OversightReview) => (r.verdict === "serious" ? 0 : r.verdict === "concern" ? 1 : 2);
  const sorted = [...reviews].sort((a, b) => worst(a) - worst(b) || b.reviewed_at.localeCompare(a.reviewed_at));
  return (
    <div className="oversight-line">
      <h3>
        Oversight <span className="muted small">reviewed {reviews.length} {reviews.length === 1 ? "decision" : "decisions"}</span>
      </h3>
      <ul className="small">
        {sorted.map((r) => (
          <li key={r.id}>
            <VerdictChip v={r.verdict} /> {deciderName(r.agent)} {KIND_LABELS[r.decision_kind] ?? r.decision_kind}: {r.decision_summary}
            {r.verdict !== "ok" && <span className="who"> {r.reason}</span>}{" "}
            <Since iso={r.reviewed_at} />
            {r.human_verdict && <span className="muted"> · a person {r.human_verdict} </span>}
          </li>
        ))}
      </ul>
      <p className="small">
        <Link to="/oversight">All reviews</Link>
      </p>
    </div>
  );
}
