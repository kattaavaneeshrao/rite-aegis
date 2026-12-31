/* Detection Review (the prototype's detection): what the Detect agent dismissed, and the weekly sample a person
   checks so its judgement can be trusted. */

import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo, useRef, useState } from "react";
import { api, post, qs } from "../api/client";
import { fetchRules } from "../api/incidents";
import { useHere } from "../console";
import { Chip, Empty, Failed, Icon, Loading, Since, stamp, EmptyState } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

interface Dismissal {
  candidate_id: string;
  product: string;
  environment: string;
  kind: string;
  component: string | null;
  entity: string | null;
  first_seen: string;
  decided_at: string;
  decided_by: string;
  confidence: number | null;
  reasoning: string;
  line: string;
  lines: number;
}
interface Review extends Dismissal {
  id: string;
  week: string;
  sampled_reason: "low_confidence" | "random";
  verdict: "correct" | "should_have_been_incident" | null;
  expected_rule: string | null;
  reviewer: string | null;
  note: string | null;
}

const KINDS = ["rule_match", "new_error_type", "rate_spike", "freshness_breach", "silence"];
const pct = (c: number | null) => (c == null ? "n/a" : `${Math.round(c * 100)}%`);

export function Detection() {
  const navigate = useNavigate();
  const tab = useParams().tab === "review" ? "review" : "dismissals";
  const reviews = useQuery({ queryKey: ["detection", "reviews"], queryFn: () => api<Review[]>("/api/v1/detection/reviews") });
  const { product } = useHere();
  const mine = (reviews.data ?? []).filter((r) => r.product === product.key);
  return (
    <>
      <div className="page-head">
        <h1>Detect Review</h1>
      </div>
      <p className="lede">What the Detect agent decided was not an incident, and the weekly sample a person checks so its judgement can be trusted.</p>
      <div className="tabs">
        {[
          ["dismissals", "Dismissals log", 0],
          ["review", "Weekly review", mine.filter((r) => !r.verdict).length],
        ].map(([id, label, count]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/detection/${id}`)}>
            {label}
            {!!count && <span className="tab__count">{count}</span>}
          </button>
        ))}
      </div>
      {tab === "dismissals" ? <Dismissals /> : reviews.isError ? <Failed what="the review sample" error={reviews.error} /> : !reviews.data ? <Loading what="the review sample" /> : <Reviews list={mine} />}
    </>
  );
}

/** This week's Monday and the three before it, as the backend's `week` (any day of the week; its Monday is used). */
function recentWeeks(): { value: string; label: string }[] {
  const monday = new Date();
  monday.setUTCHours(0, 0, 0, 0);
  monday.setUTCDate(monday.getUTCDate() - ((monday.getUTCDay() + 6) % 7));
  return [0, 1, 2, 3].map((n) => {
    const d = new Date(monday.getTime() - n * 7 * 86_400_000);
    const day = d.toLocaleDateString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
    return { value: d.toISOString().slice(0, 10), label: n ? day : `This week (from ${day})` };
  });
}

function Dismissals() {
  const { product } = useHere();
  const weeks = useMemo(recentWeeks, []);
  const [week, setWeek] = useState(weeks[0]?.value ?? "");
  const [kind, setKind] = useState("");
  const [component, setComponent] = useState("");
  const list = useQuery({
    queryKey: ["detection", "dismissals", product.key, week, kind, component],
    queryFn: () =>
      api<Dismissal[]>(
        `/api/v1/detection/dismissals${qs({ product: product.key, week: week || undefined, kind: kind || undefined, component: component || undefined })}`,
      ),
  });
  const components = [...new Set((list.data ?? []).map((d) => d.component).filter((c): c is string => !!c))];
  return (
    <>
      <div className="filters">
        <label className="field">
          Week{" "}
          <select className="ctl" value={week} onChange={(e) => setWeek(e.target.value)}>
            {weeks.map((w) => (
              <option key={w.value} value={w.value}>
                {w.label}
              </option>
            ))}
            <option value="">Any week</option>
          </select>
        </label>
        <label className="field">
          Check{" "}
          <select className="ctl" value={kind} onChange={(e) => setKind(e.target.value)}>
            <option value="">Any</option>
            {KINDS.map((k) => (
              <option key={k} value={k}>
                {k.replace(/_/g, " ")}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          Component{" "}
          <select className="ctl" value={component} onChange={(e) => setComponent(e.target.value)}>
            <option value="">Any</option>
            {[...new Set([...components, component].filter(Boolean))].map((c) => (
              <option key={c}>{c}</option>
            ))}
          </select>
        </label>
      </div>
      {list.isError ? (
        <Failed what="dismissals" error={list.error} />
      ) : !list.data ? (
        <Loading what="dismissals" />
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">Dismissed</th>
                <th scope="col">Environment</th>
                <th scope="col">Check</th>
                <th scope="col">Why it is not an incident</th>
                <th scope="col">Confidence</th>
              </tr>
            </thead>
            <tbody>
              {!list.data.length && (
                <tr>
                  <td colSpan={5}>
                    <EmptyState bare title={`No dismissals for ${product.name} yet.`} action={{ label: "See what Aegis reads", to: "/health" }}>The Detect agent lists here what it chose to ignore.</EmptyState>
                  </td>
                </tr>
              )}
              {list.data.map((d) => (
                <tr key={d.candidate_id}>
                  <td>
                    <Since iso={d.decided_at} />
                    <span className="sub">{d.decided_by}</span>
                  </td>
                  <td className="mono small">{d.environment}</td>
                  <td>
                    <Chip>{d.kind.replace(/_/g, " ")}</Chip>
                    <span className="sub mono">
                      {d.component}
                      {d.entity ? ` · ${d.entity}` : ""}
                    </span>
                  </td>
                  <td className="small">
                    {d.reasoning}
                    <span className="sub mono">
                      {d.line}
                      {d.lines > 1 ? ` (+${d.lines - 1} more)` : ""}
                    </span>
                  </td>
                  <td className="mono">{pct(d.confidence)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

function Reviews({ list }: { list: Review[] }) {
  const { product } = useHere();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const rules = useQuery({ queryKey: ["rules", product.key], queryFn: () => fetchRules(product.key), staleTime: 300_000 });
  // Read when the dialog closes; a ref, so the choice made inside the dialog is the one sent.
  const expected = useRef("");
  const mark = async (r: Review, verdict: Review["verdict"]) => {
    const wrong = verdict === "should_have_been_incident";
    expected.current = "";
    const note = await ask({
      title: wrong ? "Should have been an incident?" : "Mark it correct?",
      body: wrong ? "Say which rule it should have matched, if any; it feeds the next detection tuning." : undefined,
      content: wrong ? (
        <label className="field">
          <span className="field__label">The rule it should have matched</span>
          <select className="ctl" defaultValue="" onChange={(e) => (expected.current = e.target.value)}>
            <option value="">None: no rule describes it</option>
            {(rules.data ?? []).map((x) => (
              <option key={x.code} value={x.code}>
                {x.code} · {x.name}
              </option>
            ))}
          </select>
        </label>
      ) : undefined,
      reason: wrong ? "Why" : "Note",
      reasonOptional: !wrong,
      ok: wrong ? "Mark" : "Correct",
      tone: wrong ? "bad" : "primary",
    });
    if (note === null) return;
    try {
      const rule = wrong ? expected.current : "";
      await post(`/api/v1/detection/reviews/${r.id}`, { verdict, ...(note ? { note } : {}), ...(rule ? { expected_rule: rule } : {}) });
      toast("Recorded.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["detection", "reviews"] });
    }
  };
  return (
    <>
      <div className="banner">
        <Icon name="info" size={18} />
        <div className="banner__body">
          Last full week: every low-confidence dismissal plus a random sample. Mark each one; "should have been an incident" with
          the rule it should have matched feeds the next detection tuning.
        </div>
      </div>
      <div className="stack" style={{ marginTop: 12 }}>
        {!list.length && <Empty title={`Nothing to review for ${product.name} this week.`}>The sample is drawn from the Detect agent's dismissals, and there are none yet.</Empty>}
        {list.map((r) => (
          <section key={r.id} className="panel">
            <div className="panel__head">
              <h2 style={{ fontSize: 14 }}>
                <Chip>{r.kind.replace(/_/g, " ")}</Chip>{" "}
                <span className="mono small">
                  {r.environment} · {r.component}
                </span>
              </h2>
              <Chip tone={r.sampled_reason === "low_confidence" ? "warn" : "neutral"}>{r.sampled_reason === "low_confidence" ? "Low confidence" : "Random sample"}</Chip>
              <span className="panel__meta">
                {pct(r.confidence)} · {stamp(r.decided_at)}
              </span>
            </div>
            <p className="small">{r.reasoning}</p>
            <pre className="code">{r.line}</pre>
            {r.verdict ? (
              <p className="small">
                <Chip tone={r.verdict === "correct" ? "ok" : "bad"}>{r.verdict === "correct" ? "Correct" : "Should have been an incident"}</Chip>
                {r.expected_rule && <span className="mono"> {r.expected_rule}</span>} by {r.reviewer}
                {r.note ? `: ${r.note}` : ""}
              </p>
            ) : (
              <div className="row">
                <span className="spacer" />
                <button className="btn btn--sm btn--bad" onClick={() => void mark(r, "should_have_been_incident")}>
                  Should have been an incident
                </button>
                <button className="btn btn--sm btn--ok" onClick={() => void mark(r, "correct")}>
                  <Icon name="check" /> Correct
                </button>
              </div>
            )}
          </section>
        ))}
      </div>
    </>
  );
}
