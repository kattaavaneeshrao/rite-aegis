/* Oversight (Aegis v2): the Oversight agent reads every decision (detection, diagnosis, plan, gate, approval, verify) and gives
   a verdict: ok, concern or serious. People read the ones that matter and agree or disagree, which tells us whether to trust it. */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import { ApiError } from "../api/client";
import { fetchOversightReviews, markReview, type ReviewQuery } from "../api/oversight";
import { useOversightSummary } from "../api/queries";
import type { HumanVerdict, OversightAgent, OversightReview, OversightSummary, OversightVerdict } from "../api/types";
import { useHere } from "../console";
import { deciderName, KIND_LABELS, VerdictChip } from "../incidents/oversight";
import { displayName } from "../incidents/wording";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, Since } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const PAGE = 30;

type VerdictFilter = "attention" | "all" | OversightVerdict;
type HumanFilter = "none" | "any" | HumanVerdict;

const VERDICT_OPTIONS: { value: VerdictFilter; label: string }[] = [
  { value: "attention", label: "Concern and serious" },
  { value: "serious", label: "Serious only" },
  { value: "concern", label: "Concern only" },
  { value: "ok", label: "OK only" },
  { value: "all", label: "Any verdict" },
];
const AGENT_OPTIONS: OversightAgent[] = ["detect", "diagnose", "planning", "verify", "gate", "person"];
const HUMAN_OPTIONS: { value: HumanFilter; label: string }[] = [
  { value: "none", label: "Not marked yet" },
  { value: "agreed", label: "Agreed" },
  { value: "disagreed", label: "Disagreed" },
  { value: "any", label: "Any" },
];

/** The verdicts one filter asks for: the service takes one at a time, so "concern and serious" is two reads, merged. */
const verdictsOf = (v: VerdictFilter): (OversightVerdict | undefined)[] =>
  v === "attention" ? ["serious", "concern"] : v === "all" ? [undefined] : [v];

export function Oversight() {
  const { product } = useHere();
  const [verdict, setVerdict] = useState<VerdictFilter>("attention");
  const [agent, setAgent] = useState<"" | OversightAgent>("");
  const [human, setHuman] = useState<HumanFilter>("none");
  const [limit, setLimit] = useState(PAGE);
  const summary = useOversightSummary(product.key);

  const reads = useQueries({
    queries: verdictsOf(verdict).map((v) => {
      const f: ReviewQuery = { product: product.key, verdict: v, agent: agent || undefined, human: human === "any" ? undefined : human, limit };
      return {
        queryKey: ["oversight", "reviews", f] as const,
        queryFn: () => fetchOversightReviews(f),
        refetchInterval: 30_000,
      };
    }),
  });
  const failed = reads.find((r) => r.isError);
  const loaded = reads.every((r) => r.data);
  const rows = reads
    .flatMap((r) => r.data ?? [])
    .sort((a, b) => b.reviewed_at.localeCompare(a.reviewed_at));
  // A full page from any read means there may be more behind it.
  const more = reads.some((r) => (r.data?.length ?? 0) >= limit);

  const reset =
    <T,>(set: (v: T) => void) =>
    (e: { target: { value: string } }) => {
      set(e.target.value as T);
      setLimit(PAGE);
    };

  return (
    <>
      <div className="page-head">
        <h1>Oversight</h1>
      </div>
      <p className="lede">
        {AGENT_NAMES.oversight} watches every decision the other agents, the gate and people make, and says whether it looks right. Read what it
        flags, and agree or disagree so it can be trusted.
      </p>
      <SummaryStrip summary={summary.data} error={summary.isError ? summary.error : null} />
      <div className="filters">
        <label className="field">
          Verdict
          <select className="ctl" value={verdict} onChange={reset<VerdictFilter>(setVerdict)}>
            {VERDICT_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          Decided by
          <select className="ctl" value={agent} onChange={reset<"" | OversightAgent>(setAgent)}>
            <option value="">Anyone</option>
            {AGENT_OPTIONS.map((a) => (
              <option key={a} value={a}>
                {deciderName(a)}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          A person&apos;s mark
          <select className="ctl" value={human} onChange={reset<HumanFilter>(setHuman)}>
            {HUMAN_OPTIONS.map((o) => (
              <option key={o.value} value={o.value}>
                {o.label}
              </option>
            ))}
          </select>
        </label>
        <span className="muted small">for {product.name}</span>
      </div>
      {failed ? (
        <Failed what="the reviews" error={failed.error} />
      ) : !loaded ? (
        <Loading what="the reviews" />
      ) : !rows.length ? (
        <Empty title="No reviews here.">
          {verdict === "attention" && human === "none" && !agent
            ? "Nothing flagged is waiting for a person. Change the filters to see what Oversight found fine."
            : "No review matches these filters."}
        </Empty>
      ) : (
        <div className="stack">
          {rows.map((r) => (
            <ReviewCard key={r.id} r={r} />
          ))}
          {more && (
            <div>
              <button className="btn btn--sm" onClick={() => setLimit(limit + PAGE)}>
                Show more
              </button>
            </div>
          )}
        </div>
      )}
    </>
  );
}

function SummaryStrip({ summary, error }: { summary: OversightSummary | undefined; error: unknown }) {
  if (error) return <Failed what="the Oversight summary" error={error} />;
  if (!summary) return <Loading what="the Oversight summary" />;
  return (
    <div className="stack" style={{ marginBottom: 12 }}>
      {summary.paused && (
        <div className="banner banner--warn" role="status">
          <Icon name="pause" />
          <div className="banner__body">Oversight is paused. New decisions are not being reviewed until its switch is turned on under Agents &amp; AI Models.</div>
        </div>
      )}
      {!summary.has_model && (
        <div className="banner banner--warn" role="status">
          <Icon name="alert" />
          <div className="banner__body">Oversight has no model, so it cannot review anything. Choose one under Agents &amp; AI Models.</div>
        </div>
      )}
      <div className="kpis">
        <div className="kpi">
          <div className="kpi__value">{summary.reviewed_24h}</div>
          <div className="kpi__label">Reviewed in 24 h</div>
          <div className="kpi__sub small">
            <span>{summary.ok_24h} ok</span> · <span>{summary.concern_24h} concern</span> · <span>{summary.serious_24h} serious</span>
          </div>
        </div>
        <div className={`kpi ${summary.unreviewed_serious ? "kpi--bad" : ""}`}>
          <div className="kpi__value">{summary.unreviewed_serious}</div>
          <div className="kpi__label">Serious, not marked yet</div>
        </div>
        <div className="kpi">
          <div className="kpi__value">{summary.backlog}</div>
          <div className="kpi__label">Decisions waiting for review</div>
        </div>
        <div className="kpi">
          <div className="kpi__value">{summary.cap_per_hour}</div>
          <div className="kpi__label">Reviews at most per hour</div>
        </div>
      </div>
    </div>
  );
}

export function ReviewCard({ r }: { r: OversightReview }) {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const marked = r.human_verdict !== null;

  const mark = async (mine: HumanVerdict) => {
    const agree = mine === "agreed";
    const note = await ask({
      title: agree ? "Agree with this review?" : "Disagree with this review?",
      body: agree
        ? "You think Oversight's verdict is right."
        : "You think Oversight's verdict is wrong. Say what it got wrong; the note is kept with the review.",
      reason: agree ? "Note (optional)" : "What did it get wrong?",
      reasonOptional: agree,
      ok: agree ? "Agree" : "Disagree",
      tone: agree ? "primary" : "bad",
    });
    if (note === null) return;
    try {
      await withFreshSignIn(() => markReview(r.id, mine, note));
      toast(agree ? "Marked as agreed." : "Marked as disagreed.", "ok");
    } catch (err) {
      if (err instanceof ApiError && err.code === "ALREADY_MARKED") {
        const by = err.details?.human_by;
        toast(`It was already marked${typeof by === "string" && by ? ` by ${displayName(by)}` : ""}.`, "info");
      } else toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["oversight"] });
    }
  };

  return (
    <section className={`panel ${r.verdict === "serious" ? "panel--flag-bad" : r.verdict === "concern" ? "panel--flag-warn" : ""}`}>
      <div className="panel__head">
        <h2>
          <VerdictChip v={r.verdict} /> {deciderName(r.agent)} · {KIND_LABELS[r.decision_kind] ?? r.decision_kind}
        </h2>
        {r.human_verdict && <Chip tone={r.human_verdict === "agreed" ? "ok" : "bad"}>A person {r.human_verdict}</Chip>}
        <span className="spacer" />
        <Since iso={r.reviewed_at} />
      </div>
      <p>{r.decision_summary}</p>
      <p className="small">
        <span className="muted">Why Oversight said so:</span> {r.reason}
      </p>
      <div className="row small">
        {r.incident_id ? (
          <Link className="id" to={`/incident/${r.incident_id}`}>
            {r.incident_ref ?? "Incident"}
          </Link>
        ) : (
          <span className="muted">No incident</span>
        )}
        <span className="mono muted">{r.environment}</span>
        {r.model && <span className="mono muted">{r.model}</span>}
      </div>
      {marked && (
        <p className="small">
          <span className="muted">
            {displayName(r.human_by ?? "")} {r.human_verdict}
            {r.human_at ? <>, <Since iso={r.human_at} /></> : null}
            {r.human_note ? ":" : ""}
          </span>{" "}
          {r.human_note}
        </p>
      )}
      {!marked &&
        (can.approve || can.admin ? (
          <div className="row">
            <button className="btn btn--sm btn--primary" onClick={() => void mark("agreed")}>
              Agree
            </button>
            <button className="btn btn--sm btn--bad" onClick={() => void mark("disagreed")}>
              Disagree
            </button>
          </div>
        ) : (
          <p className="hint">Only people who can approve actions mark reviews.</p>
        ))}
    </section>
  );
}
