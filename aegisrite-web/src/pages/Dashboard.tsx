/* The dashboard (the prototype's): every environment of the application at a glance, then the selected one. */

import { Link, useNavigate } from "react-router-dom";
import { useQueries, useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { useIncidents, usePendingApprovals } from "../api/queries";
import type { Agent, Approval, Environment, IncidentListItem, Readiness } from "../api/types";
import { useHere, useScope } from "../console";
import { useSession } from "../session";
import { Chip, dur, Empty, Failed, Icon, isOpen, Loading, MODE, ModeChip, Prio, rel, Since, StateChip, type Tone, EmptyState } from "../ui/kit";
import { EnvLogsBanner } from "../ui/LogsUnreachable";
import { incidentTitle, ruleAndEntity } from "../incidents/wording";

const DAY = 86_400_000;

interface Facts {
  open: number;
  suspected: number;
  critical: number;
  waiting: number;
  resolved: number;
  review: number;
  median: number | null;
  last: string | undefined;
}

function factsOf(env: string, incidents: IncidentListItem[], approvals: Approval[]): Facts {
  const inc = incidents.filter((i) => i.environment === env);
  const open = inc.filter((i) => isOpen(i.status));
  const closed = inc.filter((i) => !isOpen(i.status));
  const times = closed
    .map((i) => i.duration_seconds)
    .filter((s) => s > 0)
    .sort((a, b) => a - b);
  return {
    open: open.filter((i) => i.status !== "SUSPECTED").length,
    suspected: open.filter((i) => i.status === "SUSPECTED").length,
    critical: open.filter((i) => i.priority === "CRITICAL").length,
    waiting: approvals.filter((a) => a.environment === env).length,
    resolved: closed.filter((i) => i.closed_at && Date.now() - new Date(i.closed_at).getTime() < DAY).length,
    review: closed.filter((i) => i.needs_review).length,
    median: times.length ? times[Math.floor(times.length / 2)] ?? null : null,
    last: inc.map((i) => i.last_seen_at).sort().at(-1),
  };
}

// Each status as the Agents page names it.
const AGENT_STATUS: Record<Agent["status"], [string, Tone, string]> = {
  running: ["Running", "ok", "ok"],
  degraded: ["Degraded", "warn", "warn"],
  no_model: ["No AI model", "warn", "warn"],
  not_deployed: ["Not deployed", "neutral", ""],
  planned: ["Planned", "info", ""],
};

export function AgentStatusChip({ status }: { status: Agent["status"] }) {
  const [label, tone, dot] = AGENT_STATUS[status] ?? [status, "neutral", ""];
  return (
    <Chip tone={tone}>
      <span className={`dot dot--${dot}`} /> {label}
    </Chip>
  );
}

export function Dashboard() {
  const { product, env } = useHere();
  const { setEnv } = useScope();
  const { can } = useSession();
  const navigate = useNavigate();
  const incidents = useIncidents({ product: product.key, scope: "all", state: "all", limit: 200 });
  const approvals = usePendingApprovals(product.key);
  const agents = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/api/v1/agents"), enabled: can.stop });
  // Whether a saved map gives each environment a log source: without one and without detections, it's not monitored.
  const maps = useQueries({
    queries: product.environments.map((e) => ({
      queryKey: ["maps", product.key, e.key],
      queryFn: () => api<{ readiness: Readiness[] }>(`/api/v1/maps/${product.key}/${e.key}`),
    })),
  });
  const readsLogs = (i: number) => (maps[i]?.data?.readiness ?? []).some((r) => r.need === "log" && r.given_by.length > 0);

  if (incidents.isError) return <Failed what="incidents" error={incidents.error} />;
  if (incidents.isLoading) return <Loading what="incidents" />;
  const all = incidents.data ?? [];
  const pending = approvals.data ?? [];
  const recent = all.filter((i) => i.environment === env.key).slice(0, 5);

  const card = (e: Environment, n: number) => {
    const x = factsOf(e.key, all, pending);
    const watched = !!x.last || readsLogs(n);
    const [label, tone]: [string, Tone] = x.critical ? ["Critical", "bad"] : x.open ? ["Degraded", "warn"] : watched ? ["Healthy", "ok"] : ["Not monitored", "neutral"];
    return (
      <button key={e.key} className={`env ${e.key === env.key ? "is-selected" : ""} ${x.critical ? "is-critical" : ""}`} onClick={() => setEnv(e.key)}>
        <span className="env__head">
          <span className="env__name">{e.key}</span>
          {e.key === env.key && (
            <Chip tone="brand" icon={false}>
              <Icon name="check" size={12} /> Selected
            </Chip>
          )}
        </span>
        <span className="row">
          <Chip tone={tone} icon={tone === "neutral" ? "alert" : undefined}>{label}</Chip>
          <ModeChip m={e.mode} />
          {!!x.critical && (
            <Chip tone="critical" icon={false}>
              <Icon name="flag" size={12} /> {x.critical} Critical
            </Chip>
          )}
        </span>
        <dl className="env__grid">
          <div>
            <dt>Open</dt>
            <dd className={x.open ? "bad" : ""}>{x.open}</dd>
          </div>
          <div>
            <dt>Waiting for a person</dt>
            <dd className={x.waiting ? "warn" : ""}>{x.waiting}</dd>
          </div>
          <div>
            <dt>Resolved, 24 h</dt>
            <dd className="ok">{x.resolved}</dd>
          </div>
          <div>
            <dt>Suspected</dt>
            <dd className={x.suspected ? "warn" : ""}>{x.suspected}</dd>
          </div>
          <div>
            <dt>Median time to close</dt>
            <dd>{x.median ? dur(x.median) : "n/a"}</dd>
          </div>
          <div>
            <dt>Last detection</dt>
            <dd className="sm">{x.last ? rel(x.last) : "n/a"}</dd>
          </div>
        </dl>
      </button>
    );
  };

  return (
    <>
      <div className="page-head">
        <h1>Dashboard</h1>
      </div>
      <p className="lede">Every environment of {product.name} at a glance. Pick one to view it in every section.</p>
      <div className="row" style={{ marginBottom: 10 }}>
        <span className="eyebrow">
          {product.name} · {product.environments.length} environments
        </span>
      </div>
      <div className="stack" style={{ marginBottom: 12 }}>
        {product.environments.map((e) => (
          <EnvLogsBanner key={e.key} product={product.key} env={e.key} />
        ))}
      </div>
      <div className="envs">{product.environments.map(card)}</div>

      <div className="row" style={{ margin: "24px 0 10px" }}>
        <h2>{env.key}</h2>
        <ModeChip m={env.mode} />
        <span className="hint">
          {MODE[env.mode] === "Observe"
            ? "Aegis watches and records what it would do; nothing runs."
            : env.mode === "supervised"
              ? "Every action needs a person's approval."
              : "Auto-tier actions run on their own."}
        </span>
      </div>
      <div className="grid2" style={{ marginTop: 16 }}>
        <section className="panel">
          <div className="panel__head">
            <h2>
              <Icon name="zap" /> Latest incidents
            </h2>
            <span className="panel__meta">
              <Link to="/action">Incidents &amp; Approvals →</Link>
            </span>
          </div>
          {recent.length ? (
            <div className="tbl-wrap">
              <table className="tbl">
                <tbody>
                  {recent.map((i) => (
                    <tr key={i.id} className="click" onClick={() => navigate(`/incident/${i.id}`)}>
                      <td>
                        <b>{incidentTitle(i)}</b>
                        <span className="sub mono">{ruleAndEntity(i)}</span>
                      </td>
                      <td>
                        <Prio p={i.priority} />
                      </td>
                      <td>
                        <StateChip s={i.status} />
                      </td>
                      <td>
                        <Since iso={i.first_seen_at} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <EmptyState bare title="Nothing in this environment yet." action={{ label: "Open the System Map", to: "/map" }}>Add the components Aegis should watch.</EmptyState>
          )}
        </section>
        <section className="panel">
          <div className="panel__head">
            <h2>
              <Icon name="bot" /> Agents
            </h2>
            <span className="panel__meta">
              <Link to="/agents">Details →</Link>
            </span>
          </div>
          {!can.stop ? (
            <div className="banner">
              <Icon name="info" size={18} />
              <div className="banner__body">Agent status is shown to Admin, Operator, OnCall and SecOps.</div>
            </div>
          ) : agents.isError ? (
            <Failed what="agents" error={agents.error} />
          ) : !agents.data ? (
            <Loading what="agents" />
          ) : agents.data.length ? (
            <div className="tbl-wrap">
              <table className="tbl">
                <tbody>
                  {agents.data.map((a) => (
                    <tr key={a.key}>
                      <td>
                        <b>{a.name}</b>
                        <span className="sub">
                          {a.autonomy_max} · {a.decisions_24h} decisions in 24 h
                        </span>
                      </td>
                      <td>
                        <AgentStatusChip status={a.status} />
                      </td>
                      <td className="mono small muted">{a.last_heartbeat_at ? `heartbeat ${rel(a.last_heartbeat_at)}` : "n/a"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <Empty title="No agents registered." />
          )}
        </section>
      </div>
    </>
  );
}
