/* Governance (the prototype's governanceTab): the kill switch, who approves, and each environment's mode and where
   its fixes go. Modes are changed in the environment's setup. Also the hosts Aegis may reach over plain http. */

import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT, AGENT_NAMES } from "../agents";
import { api, put } from "../api/client";
import { fetchActions } from "../api/incidents";
import { allowHttpHost, fetchHttpHosts, httpHostsKey, removeHttpHost } from "../api/network";
import type { AgentControl } from "../api/types";
import { useHere } from "../console";
import { useSession } from "../session";
import { useKill } from "../shell/useKill";
import { Chip, Failed, Icon, Loading, ModeChip, stamp, EmptyState } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const MEANS: Record<string, string> = {
  shadow: "Watches and records what it would do; nothing runs.",
  supervised: "Every plan waits for a person's approval.",
  autonomous: "Auto-tier plans the Decision agent is confident in run on their own; the rest need approval.",
};

/** Which of the application's actions the Decision agent may propose and run (an Admin decides; none at first). */
function AllowList() {
  const { product } = useHere();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const actions = useQuery({ queryKey: ["actions", product.key], queryFn: () => fetchActions(product.key), staleTime: 300_000 });
  const controls = useQuery({
    queryKey: ["agents", AGENT.planning, "controls"],
    queryFn: () => api<AgentControl[]>(`/api/v1/agents/${AGENT.planning}/controls`),
    enabled: can.stop,
  });
  const saved = controls.data?.find((c) => c.product === product.key && !c.environment)?.allow_list ?? [];
  const [picked, setPicked] = useState<string[] | null>(null);
  const chosen = picked ?? saved;
  const changed = picked !== null && [...picked].sort().join() !== [...saved].sort().join();
  const save = async () => {
    const reason = await ask({
      title: `Allow ${chosen.length ? chosen.join(", ") : "no actions"} for ${product.name}?`,
      body: "Only these may be proposed and run, in every environment. The kill switch, each environment's mode, a pause and each action's precondition still apply.",
      reason: "Reason",
      ok: "Save",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => put(`/api/v1/products/${product.key}/allow-list`, { actions: chosen, reason }));
      setPicked(null);
      toast("Allowed actions saved.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["agents", AGENT.planning, "controls"] });
    }
  };
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>
          <Icon name="check" /> Actions allowed for {product.name}
        </h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      {!can.stop ? (
        <p className="hint">Admin, Operator, OnCall and SecOps see which actions are allowed.</p>
      ) : actions.isError || controls.isError ? (
        <Failed what="the allowed actions" error={actions.error ?? controls.error} />
      ) : !actions.data || !controls.data ? (
        <Loading what="the allowed actions" />
      ) : !actions.data.length ? (
        <EmptyState bare title={`${product.name} has no actions yet.`} action={{ label: "Open the catalog", to: "/catalog" }}>There are none to allow. Import its pack file or add them under Catalog.</EmptyState>
      ) : (
        <>
          <p className="small">
            The {AGENT_NAMES.planning} may propose and run only the actions ticked here. A new application allows none: its incidents get
            diagnoses, but nothing is proposed to run until an Admin allows it.
          </p>
          <div className="stack" style={{ gap: 6 }}>
            {actions.data.map((a) => (
              <label key={a.code} className="row small" style={{ cursor: can.admin ? "pointer" : "default" }}>
                <input
                  type="checkbox"
                  checked={chosen.includes(a.code)}
                  disabled={!can.admin || !a.enabled}
                  onChange={(e) => setPicked(e.target.checked ? [...chosen, a.code] : chosen.filter((c) => c !== a.code))}
                />
                <span className="mono">{a.code}</span> <b>{a.name}</b>
                {!a.enabled && <Chip>Disabled in the Catalog</Chip>}
              </label>
            ))}
          </div>
          {can.admin && (
            <div className="row" style={{ marginTop: 12 }}>
              <span className="spacer" />
              {changed && (
                <button className="btn btn--sm" onClick={() => setPicked(null)}>
                  Undo
                </button>
              )}
              <button className="btn btn--sm btn--primary" onClick={() => void save()} disabled={!changed}>
                Save…
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

/** Hosts Aegis may reach over plain http, for a Loki or model server without TLS. An Admin adds and removes them;
    Aegis's own services come from .env. Kept in the database, so no restart is needed. */
function PlainHttpHosts() {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const list = useQuery({ queryKey: httpHostsKey, queryFn: fetchHttpHosts });
  const [host, setHost] = useState("");
  const change = async (title: string, body: string, ok: string, call: (reason: string) => Promise<unknown>, done: string) => {
    const reason = await ask({ title, body, reason: "Reason", ok, tone: ok === "Remove" ? "bad" : "primary" });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => call(reason));
      toast(done, "ok");
      setHost("");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: httpHostsKey });
    }
  };
  const add = () =>
    change(
      `Allow plain http to ${host.trim()}?`,
      "What passes over plain http can be read or changed on the way. Use it for a Loki or model server on a network you trust, until it has TLS.",
      "Allow",
      (reason) => allowHttpHost(host.trim(), reason),
      `Plain http to ${host.trim()} allowed.`,
    );
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>
          <Icon name="shield" /> Plain-http hosts
        </h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      <p className="small">
        Every address on a map or a model is https, except for these hosts. Allow one for a Loki or model server without TLS; maps and
        models can use it within seconds.
      </p>
      {list.isError ? (
        <Failed what="the plain-http hosts" error={list.error} />
      ) : !list.data ? (
        <Loading what="the plain-http hosts" />
      ) : (
        <>
          {list.data.hosts.length ? (
            <div className="tbl-wrap">
              <table className="tbl">
                <thead>
                  <tr>
                    <th scope="col">Host</th>
                    <th scope="col">Why</th>
                    <th scope="col">Allowed</th>
                    <th scope="col" />
                  </tr>
                </thead>
                <tbody>
                  {list.data.hosts.map((h) => (
                    <tr key={h.host}>
                      <td className="mono">{h.host}</td>
                      <td className="small">{h.reason}</td>
                      <td className="small">
                        {stamp(h.added_at)} by {h.added_by}
                      </td>
                      <td className="num">
                        {can.admin && (
                          <button
                            className="btn btn--sm"
                            onClick={() =>
                              void change(
                                `Stop allowing plain http to ${h.host}?`,
                                "New maps and models can't use it over http. A map already saved keeps being read.",
                                "Remove",
                                (reason) => removeHttpHost(h.host, reason),
                                `Plain http to ${h.host} removed.`,
                              )
                            }
                          >
                            Remove
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <p className="hint">None: every address is https.</p>
          )}
          {list.data.from_env.length > 0 && (
            <p className="hint">
              Aegis's own services, from .env: <span className="mono">{list.data.from_env.join(", ")}</span>
            </p>
          )}
          {can.admin && (
            <div className="row" style={{ marginTop: 8 }}>
              <input
                className="ctl mono"
                style={{ maxWidth: 280 }}
                placeholder="Host, e.g. 10.0.4.12 or loki.internal"
                value={host}
                maxLength={253}
                onChange={(e) => setHost(e.target.value)}
              />
              <button className="btn btn--sm btn--primary" onClick={() => void add()} disabled={!host.trim()}>
                Allow…
              </button>
            </div>
          )}
        </>
      )}
    </section>
  );
}

interface Retention {
  kind: "ask_conversations" | "audit_ledger";
  days: number;
  label: string;
  options: { days: number; label: string }[];
  updated_by: string;
  updated_at: string;
  last_run_at: string | null;
  last_removed: Record<string, number | null>;
}

const KEPT: Record<Retention["kind"], [string, string]> = {
  ask_conversations: ["Ask Aegis conversations", "Each person's questions and the answers, with what was looked up."],
  audit_ledger: [
    "Audit ledger",
    "Every change and decision Aegis records. The ledger still verifies after old blocks go: it starts from where they were removed.",
  ],
};

/** How long Ask Aegis conversations and the audit ledger are kept; what has aged out goes every day at 01:30 UTC. */
function DataRetention() {
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const list = useQuery({ queryKey: ["retention"], queryFn: () => api<Retention[]>("/api/v1/retention") });
  const change = async (r: Retention, days: number) => {
    const label = r.options.find((o) => o.days === days)?.label ?? `${days} days`;
    const reason = await ask({
      title: `Keep ${KEPT[r.kind][0].toLowerCase()} for ${label}?`,
      body: `From the next daily run at 01:30 UTC, what is older than ${label} is removed, a day at a time. Removed entries can't be brought back.`,
      reason: "Reason",
      ok: "Change",
      tone: days < r.days ? "bad" : "primary",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => put(`/api/v1/retention/${r.kind}`, { days, reason }));
      toast(`${KEPT[r.kind][0]} are now kept for ${label}.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["retention"] });
    }
  };
  const removed = (r: Retention) => {
    const parts = Object.entries(r.last_removed)
      .filter(([k, v]) => k !== "checkpoint" && typeof v === "number" && v > 0)
      .map(([k, v]) => `${v} ${k}`);
    return parts.length ? `removed ${parts.join(", ")}` : "nothing to remove";
  };
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>
          <Icon name="history" /> Data retention
        </h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      <p className="small">How long each is kept. Every day at 01:30 UTC, what is older goes, a day at a time.</p>
      {list.isError ? (
        <Failed what="the retention settings" error={list.error} />
      ) : !list.data ? (
        <Loading what="the retention settings" />
      ) : (
        <div className="stack" style={{ gap: 10 }}>
          {list.data.map((r) => (
            <div key={r.kind} className="row" style={{ alignItems: "flex-start" }}>
              <div style={{ flex: 1 }}>
                <b>{KEPT[r.kind][0]}</b>
                <div className="hint">{KEPT[r.kind][1]}</div>
                <div className="hint">
                  Last run: {r.last_run_at ? `${stamp(r.last_run_at)}, ${removed(r)}` : "not yet"} · set by {r.updated_by}
                </div>
              </div>
              <select
                className="ctl"
                style={{ maxWidth: 150 }}
                value={r.days}
                disabled={!can.admin}
                title={can.admin ? undefined : "Only an Admin changes it"}
                onChange={(e) => void change(r, Number(e.target.value))}
              >
                {r.options.map((o) => (
                  <option key={o.days} value={o.days}>
                    {o.label}
                  </option>
                ))}
              </select>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}

export function Governance() {
  const { product } = useHere();
  const { can } = useSession();
  const { kill, on, toggle, allowed } = useKill();
  const navigate = useNavigate();
  const k = kill.data;
  return (
    <>
      <div className="page-head">
        <h1>Governance</h1>
      </div>
      <p className="lede">The kill switch, who approves, which actions may run, each environment's mode, and the hosts reached over plain http.</p>
      <div className="grid2">
        <section className={`panel ${on ? "panel--flag-bad" : ""}`}>
          <div className="panel__head">
            <h2>
              <Icon name="power" /> Kill switch
            </h2>
            {kill.isError ? <Chip tone="warn">Unknown</Chip> : on ? <Chip tone="critical">ON</Chip> : <Chip tone="ok">Off</Chip>}
          </div>
          <p className="small">
            {kill.isError
              ? `Its state couldn't be read: ${kill.error instanceof Error ? kill.error.message : String(kill.error)}`
              : on
                ? "All automatic actions are frozen in every environment. The Detect agent keeps running and approvals are still recorded; nothing is called until an Admin releases it."
                : "When on, it freezes every automatic action in every environment."}
          </p>
          {k && (
            <table className="kv">
              <tbody>
                <tr>
                  <th scope="row">Last change</th>
                  <td>
                    {stamp(k.changed_at)} by {k.changed_by}
                  </td>
                </tr>
                <tr>
                  <th scope="row">Reason</th>
                  <td>{k.reason}</td>
                </tr>
              </tbody>
            </table>
          )}
          <div className="row">
            <button className={`btn ${on ? "btn--primary" : "btn--critical"}`} onClick={() => void toggle()} disabled={!k || !allowed}>
              {on ? "Release kill switch" : "Activate kill switch"}
            </button>
            <span className="hint">{on ? "Admin, recent sign-in" : "Admin, Operator, OnCall, SecOps"}</span>
          </div>
        </section>
        <section className="panel">
          <div className="panel__head">
            <h2>
              <Icon name="shield" /> Who approves
            </h2>
          </div>
          <p className="small">
            Every signed-in role may approve or reject a plan (<span className="mono">APPROVAL_ROLES</span> = Admin, Operator, OnCall,
            SecOps, CodeOwner). Nobody approves a plan they asked for or an incident they raised. Approving needs a sign-in from the
            last 15 minutes.
          </p>
          <table className="kv">
            <tbody>
              <tr>
                <th scope="row">Escalates after</th>
                <td>4 hours</td>
              </tr>
              <tr>
                <th scope="row">Expires after</th>
                <td>24 hours</td>
              </tr>
            </tbody>
          </table>
        </section>
      </div>
      <AllowList />
      <section className="panel" style={{ marginTop: 16 }}>
        <div className="panel__head">
          <h2>{product.name}'s environments</h2>
          <span className="panel__meta">changed in each environment's setup</span>
        </div>
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">Environment</th>
                <th scope="col">Mode</th>
                <th scope="col">What it means</th>
                <th scope="col" />
              </tr>
            </thead>
            <tbody>
              {product.environments.map((e) => (
                <tr key={e.key}>
                  <td className="mono">{e.key}</td>
                  <td>
                    <ModeChip m={e.mode} />
                  </td>
                  <td className="small">{MEANS[e.mode]}</td>
                  <td className="num">
                    {can.admin && (
                      <button className="btn btn--sm" onClick={() => navigate(`/apps/${product.key}/${e.key}`)}>
                        Change
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>
      <PlainHttpHosts />
      <DataRetention />
    </>
  );
}
