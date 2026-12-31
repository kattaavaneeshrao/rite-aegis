/* Security (the prototype's security): findings of Aegis's own checks of each environment (story S-01), what each
   check covers, and what people decided. Findings only inform; every role decides until RBAC permissions. */

import { useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, post, qs } from "../api/client";
import { useHere } from "../console";
import { Chip, Empty, Failed, Icon, Loading, Since, stamp, type Tone } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

export interface Finding {
  id: string;
  product: string;
  environment: string;
  detection: string;
  subject: string;
  severity: "low" | "medium" | "high" | "critical";
  title: string;
  verdict: string;
  facts: string[];
  status: "open" | "closed";
  assignee: string | null;
  escalated: boolean;
  occurrences: number;
  first_seen: string;
  last_seen: string;
  closed_at: string | null;
  closed_by: string | null;
  close_reason: string | null;
  events: { seq: number; kind: string; actor: string; text: string | null; at: string }[];
}
interface Check {
  environment: string;
  detection: string;
  name: string;
  description: string;
  state: "running" | "no_source" | "not_checked" | "failed" | "pending";
  detail: string;
  checked_at: string | null;
}
interface Activity {
  finding_id: string;
  environment: string;
  title: string;
  severity: string;
  kind: string;
  actor: string;
  text: string | null;
  at: string;
}

const TABS = [
  ["findings", "Findings"],
  ["coverage", "Coverage"],
  ["activity", "Activity log"],
] as const;
const SEV: Record<string, [string, Tone]> = { critical: ["Critical", "critical"], high: ["High", "bad"], medium: ["Medium", "warn"], low: ["Low", "neutral"] };
const CHECK: Record<Check["state"], [string, Tone]> = {
  running: ["Running", "ok"],
  no_source: ["No source", "neutral"],
  not_checked: ["Partly checked", "warn"],
  failed: ["Check failed", "bad"],
  pending: ["Not run yet", "neutral"],
};
const DID: Record<string, string> = { opened: "opened", assigned: "assigned to", note: "noted", escalated: "escalated", closed: "closed", reopened: "reopened" };

export const findingsKey = (product: string) => ["security", "findings", product];
export const fetchOpenFindings = (product: string) => api<Finding[]>(`/api/v1/security/findings${qs({ product, state: "open" })}`);

const Sev = ({ s }: { s: string }) => <Chip tone={SEV[s]?.[1] ?? "neutral"}>{SEV[s]?.[0] ?? s}</Chip>;

export function Security() {
  const navigate = useNavigate();
  const param = useParams().tab;
  const tab = TABS.find(([id]) => id === param)?.[0] ?? "findings";
  return (
    <>
      <div className="page-head">
        <h1>Security</h1>
      </div>
      <p className="lede">Findings about the data and the accounts that move it: what was measured, what it might mean, and what a person decides.</p>
      <div className="tabs">
        {TABS.map(([id, label]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/security/${id}`)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "coverage" ? <Coverage /> : tab === "activity" ? <ActivityLog /> : <Findings />}
    </>
  );
}

function Findings() {
  const { product } = useHere();
  const [state, setState] = useState<"open" | "closed" | "all">("open");
  const [sel, setSel] = useState<string | null>(null);
  const list = useQuery({
    queryKey: [...findingsKey(product.key), state],
    queryFn: () => api<Finding[]>(`/api/v1/security/findings${qs({ product: product.key, state })}`),
    refetchInterval: 60_000,
  });
  if (list.isError) return <Failed what="the findings" error={list.error} />;
  if (!list.data) return <Loading what="the findings" />;
  const chosen = list.data.find((f) => f.id === sel) ?? list.data[0];
  return (
    <>
      <div className="filters">
        <label className="field">
          Show{" "}
          <select className="ctl" value={state} onChange={(e) => setState(e.target.value as typeof state)}>
            <option value="open">Open</option>
            <option value="closed">Closed</option>
            <option value="all">All</option>
          </select>
        </label>
      </div>
      {!chosen ? (
        <Empty title={state === "open" ? `No open findings for ${product.name}.` : "No findings here."}>
          Aegis checks each environment every few minutes: secrets in its logs, failed sign-ins, database accounts that can write and
          risky map settings. See Coverage for what each check reads.
        </Empty>
      ) : (
        <div className="sec">
          <div className="sec-q">
            {list.data.map((f) => (
              <button key={f.id} className={f.id === chosen.id ? "is-on" : ""} onClick={() => setSel(f.id)}>
                <span className="row">
                  <Sev s={f.severity} />
                  <span className="mono small muted">{f.environment}</span>
                  <span className="spacer" />
                  {f.status === "closed" ? <Chip tone="ok">Closed</Chip> : f.escalated ? <Chip tone="bad">Escalated</Chip> : <Chip tone="warn">Open</Chip>}
                </span>
                <b>{f.title}</b>
                <span className="mono small muted">
                  {f.subject} · <Since iso={f.last_seen} />
                </span>
              </button>
            ))}
          </div>
          <Detail id={chosen.id} />
        </div>
      )}
    </>
  );
}

function Detail({ id }: { id: string }) {
  const { product } = useHere();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const f = useQuery({ queryKey: ["security", "finding", id], queryFn: () => api<Finding>(`/api/v1/security/findings/${id}`) });
  if (f.isError) return <Failed what="the finding" error={f.error} />;
  if (!f.data) return <Loading what="the finding" />;
  const x = f.data;
  const act = async (action: "assign" | "note" | "escalate" | "close" | "reopen") => {
    let text: string | null = "";
    if (action !== "assign") {
      text = await ask({
        title: { note: "Add a note", escalate: "Escalate this finding?", close: "Close this finding?", reopen: "Reopen this finding?" }[action],
        body:
          action === "escalate"
            ? "It goes one severity up and is marked escalated."
            : action === "close"
              ? "Say what was done or why it needs nothing. It opens anew if Aegis sees it again."
              : undefined,
        reason: action === "note" ? "Note" : "Reason",
        ok: { note: "Add note", escalate: "Escalate", close: "Close", reopen: "Reopen" }[action],
        tone: action === "escalate" ? "bad" : "primary",
      });
      if (text === null) return;
    }
    try {
      await post<Finding>(`/api/v1/security/findings/${id}:decide`, { action, ...(text ? { text } : {}) });
      toast({ assign: "Assigned to you.", note: "Note added.", escalate: "Escalated.", close: "Closed.", reopen: "Reopened." }[action], "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["security"] });
      void queries.invalidateQueries({ queryKey: findingsKey(product.key) });
    }
  };
  const open = x.status === "open";
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>{x.title}</h2>
        <Sev s={x.severity} />
        <span className="panel__meta">
          {x.environment} · seen {x.occurrences}× · since {stamp(x.first_seen)}
        </span>
      </div>
      <div className={`banner banner--${open ? "bad" : "ok"}`}>
        <Icon name={open ? "octagon" : "check"} size={18} />
        <div className="banner__body">
          {open ? x.verdict : `Closed by ${x.closed_by} ${x.closed_at ? stamp(x.closed_at) : ""}: ${x.close_reason ?? ""}`}
        </div>
      </div>
      <h3>Measured facts</h3>
      <ul className="bul small">
        {x.facts.map((fact) => (
          <li key={fact} className={fact.startsWith("Example") ? "mono" : undefined}>
            {fact}
          </li>
        ))}
      </ul>
      {!open && (
        <>
          <h3>What it meant</h3>
          <p className="small">{x.verdict}</p>
        </>
      )}
      <p className="hint">
        {x.assignee ? `Assigned to ${x.assignee}. ` : "Not assigned. "}A finding only informs: nothing was held or changed because of it.
      </p>
      {open ? (
        <div className="row">
          <button className="btn btn--sm" onClick={() => void act("assign")}>
            Assign to me
          </button>
          <button className="btn btn--sm" onClick={() => void act("note")}>
            Add note
          </button>
          <button className="btn btn--sm" onClick={() => void act("escalate")} disabled={x.severity === "critical" && x.escalated}>
            Escalate…
          </button>
          <span className="spacer" />
          <button className="btn btn--sm btn--primary" onClick={() => void act("close")}>
            Close…
          </button>
        </div>
      ) : (
        <div className="row">
          <span className="spacer" />
          <button className="btn btn--sm" onClick={() => void act("reopen")}>
            Reopen…
          </button>
        </div>
      )}
      <h3 style={{ marginTop: 12 }}>History</h3>
      <ul className="timeline">
        {[...x.events].reverse().map((e) => (
          <li key={e.seq}>
            <time>{stamp(e.at)}</time>
            <i />
            <div>
              {DID[e.kind] ?? e.kind}
              {e.text ? `: ${e.text}` : ""}
              <span className="who">{e.actor}</span>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}

function Coverage() {
  const { product } = useHere();
  const checks = useQuery({
    queryKey: ["security", "coverage", product.key],
    queryFn: () => api<Check[]>(`/api/v1/security/coverage${qs({ product: product.key })}`),
    refetchInterval: 60_000,
  });
  if (checks.isError) return <Failed what="the coverage" error={checks.error} />;
  if (!checks.data) return <Loading what="the coverage" />;
  const count = (states: Check["state"][]) => checks.data.filter((c) => states.includes(c.state)).length;
  return (
    <>
      <div className="kpis">
        <div className="kpi kpi--ok">
          <div className="kpi__value">{count(["running"])}</div>
          <div className="kpi__label">Checks running</div>
        </div>
        <div className="kpi kpi--warn">
          <div className="kpi__value">{count(["not_checked", "pending"])}</div>
          <div className="kpi__label">Partly checked or not run yet</div>
        </div>
        <div className="kpi">
          <div className="kpi__value">{count(["no_source"])}</div>
          <div className="kpi__label">Nothing to check yet</div>
        </div>
        <div className="kpi kpi--bad">
          <div className="kpi__value">{count(["failed"])}</div>
          <div className="kpi__label">Check failed</div>
        </div>
      </div>
      <div className="tbl-wrap" style={{ marginTop: 16 }}>
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Environment</th>
              <th scope="col">Check</th>
              <th scope="col">State</th>
              <th scope="col">What it read</th>
              <th scope="col">Last run</th>
            </tr>
          </thead>
          <tbody>
            {checks.data.map((c) => (
              <tr key={`${c.environment}|${c.detection}`}>
                <td className="mono">{c.environment}</td>
                <td>
                  <b>{c.name}</b>
                  <span className="sub">{c.description}</span>
                </td>
                <td>
                  <Chip tone={CHECK[c.state][1]}>{CHECK[c.state][0]}</Chip>
                </td>
                <td className="small">{c.detail}</td>
                <td className="small">{c.checked_at ? <Since iso={c.checked_at} /> : <span className="muted">never</span>}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="hint" style={{ marginTop: 8 }}>
        Each check reads only what Aegis already holds, so it works for every application. Checks of each application's own audit and
        access logs come later.
      </p>
    </>
  );
}

function ActivityLog() {
  const { product } = useHere();
  const list = useQuery({
    queryKey: ["security", "activity", product.key],
    queryFn: () => api<Activity[]>(`/api/v1/security/activity${qs({ product: product.key })}`),
    refetchInterval: 60_000,
  });
  if (list.isError) return <Failed what="the activity log" error={list.error} />;
  if (!list.data) return <Loading what="the activity log" />;
  if (!list.data.length) return <Empty title="Nothing has happened to a finding yet." />;
  return (
    <section className="panel">
      <ul className="timeline">
        {list.data.map((a) => (
          <li key={`${a.finding_id}|${a.at}|${a.kind}`}>
            <time>{stamp(a.at)}</time>
            <i />
            <div>
              <span className="mono small">{a.environment}</span> {a.title}: {DID[a.kind] ?? a.kind}
              {a.text && a.kind !== "opened" ? ` (${a.text})` : ""}
              <span className="who">{a.actor}</span>
            </div>
          </li>
        ))}
      </ul>
    </section>
  );
}
