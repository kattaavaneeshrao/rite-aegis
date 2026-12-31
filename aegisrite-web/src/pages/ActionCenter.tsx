/* Incidents & Approvals (the prototype's actionCenter): incidents with their filters, pending approvals, suspected
   incidents and recent activity. Filters live in the address, so a link can open a filtered view. */

import { Fragment, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { fetchAuditBlocks } from "../api/incidents";
import { useIncidents, usePendingApprovals } from "../api/queries";
import { useHere } from "../console";
import { ApprovalCard, SuspectedPanel } from "../incidents/parts";
import { Seen } from "../incidents/occurrence";
import { WatchChip } from "../incidents/watch";
import { Chip, dur, Empty, Failed, Icon, Loading, Prio, rel, Since, stamp, StateChip, TierChip } from "../ui/kit";
import { classificationChip, componentDown, faultLabel, incidentTitle, isUnknownFault, outcomeLabel, ruleAndEntity } from "../incidents/wording";

const TABS = ["incidents", "approvals", "suspected", "activity"] as const;
type Tab = (typeof TABS)[number];

export function ActionCenter() {
  const { product } = useHere();
  const navigate = useNavigate();
  const raw = useParams().tab ?? "";
  const tab: Tab = (TABS as readonly string[]).includes(raw) ? (raw as Tab) : "incidents";
  const pending = usePendingApprovals(product.key);
  const suspected = useIncidents({ product: product.key, scope: "all", state: "suspected" });

  const tabs: [Tab, string, number | undefined][] = [
    ["incidents", "Incidents", undefined],
    ["approvals", "Pending Approvals", pending.data?.length],
    ["suspected", "Suspected", suspected.data?.length],
    ["activity", "Recent Activity", undefined],
  ];
  return (
    <>
      <div className="page-head">
        <h1>Incidents &amp; Approvals</h1>
      </div>
      <p className="lede">What Aegis found, what it proposes and what waits for a person.</p>
      <div className="tabs" role="tablist">
        {tabs.map(([id, label, count]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/action/${id}`)}>
            {label}
            {!!count && <span className="tab__count">{count}</span>}
          </button>
        ))}
      </div>
      {tab === "incidents" && <IncidentsTab />}
      {tab === "approvals" &&
        (pending.isError ? (
          <Failed what="pending approvals" error={pending.error} />
        ) : !pending.data ? (
          <Loading what="pending approvals" />
        ) : (
          <ApprovalsTab />
        ))}
      {tab === "suspected" &&
        (suspected.isError ? (
          <Failed what="suspected incidents" error={suspected.error} />
        ) : !suspected.data ? (
          <Loading what="suspected incidents" />
        ) : suspected.data.length ? (
          <div className="stack">
            {suspected.data.map((i) => (
              <SuspectedPanel key={i.id} i={i} showIncident />
            ))}
          </div>
        ) : (
          <Empty icon="check" title="No suspected incidents." action={{ label: "See all incidents", to: "/action/incidents" }}>Aegis raises one here when it is not sure a fault is real.</Empty>
        ))}
      {tab === "activity" && <ActivityTab />}
    </>
  );
}

function IncidentsTab() {
  const { product, env } = useHere();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const f = {
    scope: (params.get("scope") as "environment" | "all") ?? "environment",
    state: (params.get("state") as "open" | "suspected" | "closed" | "watching" | "all") ?? "open",
    priority: params.get("priority") ?? "",
    tier: params.get("tier") ?? "",
    review: params.get("review") === "1",
    // Storms fold their member incidents into one row, unless the link says group=0.
    group: params.get("group") !== "0",
  };
  const [open, setOpen] = useState<Set<string>>(new Set());
  const toggle = (id: string) =>
    setOpen((cur) => {
      const next = new Set(cur);
      if (!next.delete(id)) next.add(id);
      return next;
    });
  const set = (k: string, v: string) => {
    const next = new URLSearchParams(params);
    if (v) next.set(k, v);
    else next.delete(k);
    setParams(next, { replace: true });
  };
  const rows = useIncidents({
    product: product.key,
    environment: f.scope === "environment" ? env.key : undefined,
    scope: f.scope,
    state: f.state,
    priority: f.priority || undefined,
    tier: f.tier || undefined,
    review: f.review ? "needs_review" : undefined,
    group: f.group ? "storm" : undefined,
  });
  const reviewCount = useIncidents({ product: product.key, scope: "all", state: "all", review: "needs_review" });
  const sel = (k: string, value: string, opts: [string, string][]) => (
    <select className="ctl" value={value} onChange={(e) => set(k, e.target.value)}>
      {opts.map(([v, l]) => (
        <option key={v} value={v}>
          {l}
        </option>
      ))}
    </select>
  );
  // Open, here, means not suspected: suspected ones have their own tab.
  const shown = (rows.data ?? []).filter((i) => f.state !== "open" || i.status !== "SUSPECTED");

  return (
    <>
      <div className="filters">
        <label className="field">
          Scope{" "}
          {sel("scope", f.scope, [
            ["environment", env.key],
            ["all", "All environments"],
          ])}
        </label>
        <label className="field">
          State{" "}
          {sel("state", f.state, [
            ["open", "Open"],
            ["suspected", "Suspected"],
            ["watching", "Watching"],
            ["closed", "Closed"],
            ["all", "All"],
          ])}
        </label>
        <label className="field">
          Priority{" "}
          {sel("priority", f.priority, [
            ["", "Any"],
            ["CRITICAL", "Critical"],
            ["HIGH", "High"],
            ["MEDIUM", "Medium"],
            ["LOW", "Low"],
          ])}
        </label>
        <label className="field">
          Handling{" "}
          {sel("tier", f.tier, [
            ["", "Any"],
            ["auto", "Auto"],
            ["approve", "Needs approval"],
            ["human", "Human action"],
            ["investigate", "Investigate"],
          ])}
        </label>
        <label className="field">
          <input type="checkbox" checked={f.group} onChange={(e) => set("group", e.target.checked ? "" : "0")} /> Group storms
        </label>
        <button className={`btn ${f.review ? "btn--primary" : ""}`} onClick={() => set("review", f.review ? "" : "1")}>
          Needs categorising <Chip tone="warn">{reviewCount.data?.length ?? "…"}</Chip>
        </button>
      </div>
      {rows.isError ? (
        <Failed what="incidents" error={rows.error} />
      ) : rows.isLoading ? (
        <Loading what="incidents" />
      ) : shown.length ? (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">Incident</th>
                <th scope="col">Priority</th>
                <th scope="col">Handling</th>
                <th scope="col">Status</th>
                <th scope="col">What Aegis did</th>
                <th scope="col">Duration</th>
                <th scope="col">Detected</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((i) => (
                <Fragment key={i.id}>
                <tr className="click" onClick={() => navigate(`/incident/${i.id}`)}>
                  <td>
                    <b>{incidentTitle(i)}</b>
                    <span className="sub">
                      <span className="id">{i.incident_key}</span>
                      {f.scope === "all" && (
                        <>
                          {" · "}
                          <span className="mono">{i.environment}</span>
                        </>
                      )}{" "}
                      ·{" "}
                      <span className="mono">{ruleAndEntity(i)}</span>
                    </span>
                    <Seen i={i} />
                    {!!i.members?.length && (
                      <button
                        className="btn btn--sm"
                        style={{ marginTop: 4 }}
                        aria-expanded={open.has(i.id)}
                        onClick={(e) => {
                          e.stopPropagation();
                          toggle(i.id);
                        }}
                      >
                        {open.has(i.id) ? "Hide" : "Show"} {i.members.length} folded incident{i.members.length === 1 ? "" : "s"} ·{" "}
                        {i.affected_components?.length ?? 0} component{i.affected_components?.length === 1 ? "" : "s"}
                      </button>
                    )}
                    <span className="row" style={{ marginTop: 4 }}>
                      {i.needs_review && <Chip tone="warn">Needs categorising</Chip>}
                      <Chip tone={componentDown(i) ? "bad" : isUnknownFault(i) ? "ai" : undefined}>{classificationChip(i)}</Chip>
                    </span>
                  </td>
                  <td>
                    <Prio p={i.priority} />
                  </td>
                  <td>
                    <TierChip t={i.tier} />
                  </td>
                  <td>
                    <span className="row" style={{ flexWrap: "wrap" }}>
                      <StateChip s={i.status} />
                      <WatchChip i={i} />
                    </span>
                  </td>
                  <td className="small">{outcomeLabel(i)}</td>
                  <td className="mono small">{dur(i.duration_seconds)}</td>
                  <td>
                    <Since iso={i.first_seen_at} />
                  </td>
                </tr>
                {open.has(i.id) &&
                  i.members?.map((m) => (
                    <tr key={m.id} className="click" onClick={() => navigate(`/incident/${m.id}`)}>
                      <td style={{ paddingLeft: 28 }}>
                        <b className="small">{incidentTitle(m)}</b>
                        <span className="sub">
                          <span className="mono">{isUnknownFault(m) ? m.entity : `${m.rule_id} · ${m.entity}`}</span>
                        </span>
                      </td>
                      <td>
                        <Prio p={m.priority} />
                      </td>
                      <td />
                      <td>
                        <StateChip s={m.status} />
                      </td>
                      <td className="small">{`seen ${m.detection_count}× · last ${rel(m.last_seen_at)}`}</td>
                      <td />
                      <td>
                        <Since iso={m.first_seen_at} />
                      </td>
                    </tr>
                  ))}
                </Fragment>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <Empty title="No incidents match." action={{ label: "Check System Health", to: "/health" }}>Change the filters, or widen the scope to all environments.</Empty>
      )}
    </>
  );
}

function ApprovalsTab() {
  const { product } = useHere();
  const [params, setParams] = useSearchParams();
  const priority = params.get("priority") ?? "";
  const rule = params.get("rule") ?? "";
  const list = useQuery({
    queryKey: ["approvals", { product: product.key, priority, rule }],
    queryFn: () =>
      api<import("../api/types").Approval[]>(
        `/api/v1/approvals?state=pending&product=${product.key}${priority ? `&priority=${priority}` : ""}${rule ? `&rule=${rule}` : ""}`,
      ),
    refetchInterval: 15_000,
  });
  const set = (k: string, v: string) => {
    const next = new URLSearchParams(params);
    if (v) next.set(k, v);
    else next.delete(k);
    setParams(next, { replace: true });
  };
  const rules = [...new Set((list.data ?? []).map((a) => a.rule_id).filter((r): r is string => !!r))];
  return (
    <>
      <div className="filters">
        <label className="field">
          Priority{" "}
          <select className="ctl" value={priority} onChange={(e) => set("priority", e.target.value)}>
            <option value="">Any</option>
            <option value="CRITICAL">Critical</option>
            <option value="HIGH">High</option>
            <option value="MEDIUM">Medium</option>
            <option value="LOW">Low</option>
          </select>
        </label>
        <label className="field">
          Fault{" "}
          <select className="ctl" value={rule} onChange={(e) => set("rule", e.target.value)}>
            <option value="">Any</option>
            {[...new Set([...rules, rule].filter(Boolean))].map((r) => (
              <option key={r} value={r}>
                {faultLabel({ rule_id: r })}
              </option>
            ))}
          </select>
        </label>
        <span className="hint">Oldest first. First decision wins.</span>
      </div>
      {list.isError ? (
        <Failed what="pending approvals" error={list.error} />
      ) : !list.data ? (
        <Loading what="pending approvals" />
      ) : list.data.length ? (
        <div className="stack">
          {list.data.map((a) => (
            <ApprovalCard key={a.id} a={a} showIncident />
          ))}
        </div>
      ) : (
        <Empty icon="check" title="Nothing is waiting for a decision." action={{ label: "Go to the dashboard", to: "/dashboard" }}>New requests appear here and in the sidebar badge.</Empty>
      )}
    </>
  );
}

function ActivityTab() {
  const blocks = useQuery({ queryKey: ["audit", "recent"], queryFn: () => fetchAuditBlocks(12), refetchInterval: 30_000 });
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="history" /> Recent activity
        </h2>
        <span className="panel__meta">from the audit ledger</span>
      </div>
      {blocks.isError ? (
        <Failed what="recent activity" error={blocks.error} />
      ) : !blocks.data ? (
        <Loading what="recent activity" />
      ) : (
        <ul className="timeline">
          {blocks.data.map((b) => (
            <li key={b.id}>
              <time>{stamp(b.timestamp)}</time>
              <i style={{ ["--tl" as string]: `var(--${/APPROV|KILL/.test(b.event_type) ? "warn" : /RESOLV/.test(b.event_type) ? "ok" : "brand"})` }} />
              <div>
                <b>{b.event_type.replace(/_/g, " ").toLowerCase().replace(/^\w/, (c) => c.toUpperCase())}</b>
                {b.reason && ` · ${b.reason}`}
                <span className="who">
                  {b.actor ?? "Aegis"} · {b.target_type} {b.target_id}
                </span>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
