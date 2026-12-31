/* Interval reviews on the Audit page (Aegis v2): every so often the Audit agent reviews a sample of closed incidents, Detect's
   dismissals and Oversight's own verdicts, and writes a report. People read the findings here; an Admin can ask for one now. */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import { ApiError } from "../api/client";
import { fetchAuditReport, fetchAuditReports, runAuditReview } from "../api/oversight";
import type { AuditFinding, AuditReport } from "../api/types";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, Since, stamp, type Tone } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const PAGE = 20;
const SEVERITY: Record<AuditFinding["severity"], [string, Tone]> = {
  info: ["Info", "info"],
  concern: ["Concern", "warn"],
  serious: ["Serious", "bad"],
};
const day = (iso: string) => new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
const period = (r: AuditReport) => `${day(r.period_start)} to ${day(r.period_end)}`;

export function AuditReports() {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [open, setOpen] = useState<string | null>(null);
  const [limit, setLimit] = useState(PAGE);
  const [starting, setStarting] = useState(false);
  const list = useQuery({
    queryKey: ["audit", "reports", limit],
    queryFn: () => fetchAuditReports(limit),
    refetchInterval: 30_000,
  });

  const run = async () => {
    const reason = await ask({
      title: "Run an interval review now?",
      body: `${AGENT_NAMES.audit} reviews a sample of closed incidents, Detect's dismissals and Oversight's verdicts, and writes a report. It takes a few minutes and uses the model.`,
      reason: "Reason",
      ok: "Run the review",
      tone: "primary",
    });
    if (reason === null) return;
    setStarting(true);
    try {
      await withFreshSignIn(() => runAuditReview(reason));
      toast("Started: the report appears here when it is done.", "ok");
    } catch (err) {
      if (err instanceof ApiError && err.code === "ALREADY_RUNNING") toast("A review is already running; its report appears here when it is done.", "info");
      else toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setStarting(false);
      void queries.invalidateQueries({ queryKey: ["audit", "reports"] });
    }
  };

  if (open) return <ReportView id={open} onBack={() => setOpen(null)} />;
  return (
    <>
      <p className="lede">
        On a schedule, {AGENT_NAMES.audit} reviews a sample of closed incidents (was the plan sound, did Verify agree with the outcome), what Detect dismissed
        and what Oversight flagged, and writes what it found.
      </p>
      <div className="row" style={{ marginBottom: 12 }}>
        <span className="spacer" />
        {can.admin && (
          <button className="btn" onClick={() => void run()} disabled={starting}>
            <Icon name="play" /> {starting ? "Starting…" : "Run a review now"}
          </button>
        )}
      </div>
      {list.isError ? (
        <Failed what="the interval reviews" error={list.error} />
      ) : !list.data ? (
        <Loading what="the interval reviews" />
      ) : !list.data.length ? (
        <Empty title="No interval review yet.">The first report appears after the next scheduled review{can.admin ? ", or run one now" : ""}.</Empty>
      ) : (
        <>
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Period</th>
                  <th scope="col">Written</th>
                  <th scope="col">Sample</th>
                  <th scope="col">Findings</th>
                  <th scope="col">Summary</th>
                  <th scope="col" />
                </tr>
              </thead>
              <tbody>
                {list.data.map((r) => (
                  <tr key={r.id}>
                    <td className="small">{period(r)}</td>
                    <td>
                      <Since iso={r.created_at} />
                    </td>
                    <td className="mono">{r.sample_size}</td>
                    <td>
                      <Chip tone={r.findings_count ? "warn" : "ok"}>{r.findings_count}</Chip>
                    </td>
                    <td className="small">
                      {r.status === "partial" && <Chip tone="warn">partial</Chip>} {r.summary}
                    </td>
                    <td>
                      <button className="btn btn--sm" onClick={() => setOpen(r.id)}>
                        Open
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {list.data.length >= limit && (
            <div className="row" style={{ marginTop: 12 }}>
              <button className="btn btn--sm" onClick={() => setLimit(limit + PAGE)}>
                Show more
              </button>
            </div>
          )}
        </>
      )}
    </>
  );
}

function ReportView({ id, onBack }: { id: string; onBack: () => void }) {
  const q = useQuery({ queryKey: ["audit", "report", id], queryFn: () => fetchAuditReport(id) });
  const back = (
    <div className="row" style={{ marginBottom: 12 }}>
      <button className="btn btn--sm" onClick={onBack}>
        <Icon name="back" /> All interval reviews
      </button>
    </div>
  );
  if (q.isError)
    return (
      <>
        {back}
        <Failed what="the report" error={q.error} />
      </>
    );
  if (!q.data)
    return (
      <>
        {back}
        <Loading what="the report" />
      </>
    );
  const r = q.data;
  // Findings name incidents by id; the sample knows their references.
  const refOf = (incidentId: string) => r.sample.find((s) => s.incident_id === incidentId)?.incident_ref ?? `${incidentId.slice(0, 8)}…`;
  return (
    <div className="stack">
      {back}
      <section className="panel">
        <div className="panel__head">
          <h2>
            <Icon name="clip" /> Review of {period(r)}
          </h2>
          {r.status === "partial" && <Chip tone="warn">partial</Chip>}
          <span className="panel__meta" title={stamp(r.created_at)}>
            written <Since iso={r.created_at} />
          </span>
        </div>
        <p>{r.summary}</p>
        {r.status === "partial" && (
          <p className="hint">The review did not finish everything: part of the sample or a model answer is missing, so read the findings as incomplete.</p>
        )}
        <p className="small muted">
          {r.sample_size} {r.sample_size === 1 ? "incident" : "incidents"} sampled · {r.findings_count} {r.findings_count === 1 ? "finding" : "findings"}
        </p>
      </section>
      <section className="panel">
        <div className="panel__head">
          <h2>
            <Icon name="flag" /> Findings
          </h2>
        </div>
        {!r.findings.length ? (
          <p className="muted">The review found nothing to flag.</p>
        ) : (
          <ul className="timeline">
            {r.findings.map((f, n) => {
              const [label, tone] = SEVERITY[f.severity] ?? [f.severity, "neutral" as Tone];
              return (
                <li key={`${n}-${f.title}`}>
                  <i style={{ ["--tl" as string]: `var(--${f.severity === "serious" ? "bad" : f.severity === "concern" ? "warn" : "info"})` }} />
                  <div>
                    <Chip tone={tone}>{label}</Chip> <b>{f.title}</b>
                    <p className="small">{f.detail}</p>
                    {(f.incident_ids.length > 0 || f.audit_block_ids.length > 0) && (
                      <p className="small">
                        {f.incident_ids.map((i) => (
                          <Link key={i} className="id" to={`/incident/${i}`} style={{ marginRight: 8 }}>
                            {refOf(i)}
                          </Link>
                        ))}
                        {f.audit_block_ids.map((b) => (
                          <span key={b} className="mono muted" style={{ marginRight: 8 }} title={b}>
                            block {b.slice(0, 8)}
                          </span>
                        ))}
                      </p>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
        )}
      </section>
      <section className="panel">
        <div className="panel__head">
          <h2>
            <Icon name="history" /> Sample reviewed
          </h2>
        </div>
        {!r.sample.length ? (
          <p className="muted">No incident was sampled.</p>
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Incident</th>
                  <th scope="col">Outcome</th>
                  <th scope="col">Note</th>
                </tr>
              </thead>
              <tbody>
                {r.sample.map((s) => (
                  <tr key={s.incident_id}>
                    <td>
                      <Link className="id" to={`/incident/${s.incident_id}`}>
                        {s.incident_ref}
                      </Link>
                    </td>
                    <td className="small">{s.outcome}</td>
                    <td className="small">{s.note}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
