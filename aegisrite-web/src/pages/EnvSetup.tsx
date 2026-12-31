/* One environment's setup (the prototype's envPage, Admins): the steps to get Aegis watching and acting there, then
   what belongs to the environment itself: its mode (story M-11) and which agents are paused there. What it connects
   to, the Action endpoint approved fixes go to included, is on its System Map. */

import { useEffect, type ReactNode } from "react";
import { Link, useLocation, useNavigate, useParams } from "react-router-dom";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT_KEYS, AGENT_NAMES, type AgentKey } from "../agents";
import { api, patch, post } from "../api/client";
import { fetchActions, fetchRuns } from "../api/incidents";
import { fetchMap, fetchTypes, type ComponentType } from "../api/maps";
import { keys, useIncidents } from "../api/queries";
import type { AgentControl, Environment, Product } from "../api/types";
import { kindsOf, setupOf, typeIndex, type Setup } from "../apps/setup";
import { useScope } from "../console";
import { CodeRepositorySection } from "../settings/CodeRepository";
import { MAP_STATE, shownOf } from "../map/Canvas";
import { useSession } from "../session";
import { Chip, Failed, Icon, Loading, MODE, ModeChip, Since, type Tone, EmptyState } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

// What pausing each agent in one environment stops.
const ENV_AGENT_STOPS: Record<AgentKey, string> = {
  detect: "Stops judging this environment's candidates; lines are still read and kept.",
  diagnose: "Stops diagnosing incidents here: their causes, scope and recommended fixes.",
  planning: "Stops planning and proposing actions here; incidents still open.",
  verify: "Stops checking that a fix worked here; an applied fix is left unchecked.",
  oversight: "Stops its review of decisions here; the decision log is still written.",
  audit: "Stops the hourly ledger check and the periodic review here.",
  assistant: "Stops Ask Aegis, the health commentary and shift reports here.",
};
export const ENV_AGENTS: [AgentKey, string, string][] = AGENT_KEYS.map((k) => [k, AGENT_NAMES[k], ENV_AGENT_STOPS[k]]);
const STATE_TONE: Record<string, Tone> = { ok: "ok", warn: "warn", bad: "bad", unknown: "neutral" };
const RUN_TONE: Record<string, Tone> = { succeeded: "ok", running: "info", failed: "bad", refused: "warn", precondition_failed: "warn" };
// Outcomes after which an incident has action calls to show.
const RAN = new Set(["running", "ran_verified", "ran_failed", "refused", "precondition_failed"]);
const list = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : typeof v === "string" && v ? v.split(",").map((x) => x.trim()) : []);

function Pick({ on, disabled, title, hint, onPick }: { on: boolean; disabled?: boolean; title: string; hint: ReactNode; onPick: () => void }) {
  return (
    <label
      className="inset row"
      style={{ flexWrap: "nowrap", alignItems: "flex-start", cursor: disabled ? "not-allowed" : "pointer", outline: on ? "1px solid var(--brand-fill)" : undefined, opacity: disabled && !on ? 0.6 : 1 }}
    >
      <input type="radio" checked={on} disabled={disabled} onChange={onPick} />
      <span>
        <b>{title}</b>
        <br />
        <span className="hint">{hint}</span>
      </span>
    </label>
  );
}

export function EnvSetup() {
  const { product: pk = "", env: ek = "" } = useParams();
  const { products } = useScope();
  const p = products.find((x) => x.key === pk);
  const e = p?.environments.find((x) => x.key === ek);
  const types = useQuery({ queryKey: ["maps", "types"], queryFn: fetchTypes, staleTime: 600_000 });
  const map = useQuery({ queryKey: ["maps", pk, ek], queryFn: () => fetchMap(pk, ek), enabled: !!e, refetchInterval: 15_000 });
  // A link such as /apps/RITESYNC/DEV#code-repository (the Add an app checklist, a refused code fix) scrolls to that section.
  const { hash } = useLocation();
  const ready = !!(p && e && map.data && types.data);
  useEffect(() => {
    if (hash && ready) document.getElementById(decodeURIComponent(hash.slice(1)))?.scrollIntoView?.({ block: "start" });
  }, [hash, ready]);
  if (!p || !e)
    return (
      <div className="panel">
        <div className="empty">
          <b>Environment not found.</b>
          <Link to="/apps">Back to Applications &amp; Environments</Link>
        </div>
      </div>
    );
  if (map.isError || types.isError) return <Failed what={`${ek}'s map`} error={map.error ?? types.error} />;
  if (!map.data || !types.data) return <Loading what={`${ek}'s setup`} />;
  const t = typeIndex(types.data.types);
  return <Page p={p} e={e} s={setupOf(e, map.data, t)} types={t} />;
}

function Page({ p, e, s, types }: { p: Product; e: Environment; s: Setup; types: Record<string, ComponentType> }) {
  const navigate = useNavigate();
  const { goTo } = useScope();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const openMap = () => {
    goTo(p.key, e.key);
    navigate("/map");
  };
  const firstMapStep = s.steps.find((x) => !x.done && x.act === "map");
  const watched = s.map.components.filter((c) => c.type !== "aegis");
  // Auto-tier fixes run without a person, so Autonomous needs somewhere to send them.
  const canAuto = !!s.actions;

  const change = async (body: { mode: string }, title: string, text: string) => {
    const reason = await ask({ title, body: text, reason: "Reason", ok: "Change" });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => patch<Product>(`/api/v1/products/${p.key}/environments/${e.key}`, { ...body, reason }));
      toast(`${e.key} changed.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: keys.products });
    }
  };
  const modes: [string, string][] = [
    ["shadow", "Watches and records what it would do; nothing runs. For a new or sensitive environment."],
    ["supervised", "Every plan waits for a person's approval, with the Decision agent's confidence and reasoning."],
    [
      "autonomous",
      canAuto
        ? "Skips approval for auto-tier plans the Decision agent is confident in; doubtful plans and the rest still need approval."
        : "Only once the map has an Action endpoint, tested and saved.",
    ],
  ];

  return (
    <>
      <Link to="/apps" className="small">
        <Icon name="back" size={14} /> Applications &amp; Environments
      </Link>
      <div className="page-head" style={{ marginTop: 8 }}>
        <h1>{e.key}</h1>
        <span className="eyebrow">{p.name} · environment setup</span>
        <span className="spacer" />
        <button className="btn" onClick={openMap}>
          <Icon name="map" /> {s.map.version ? "Open its map" : "Build its map"}
        </button>
      </div>
      <div className="row" style={{ marginBottom: 12 }}>
        <ModeChip m={e.mode} />
        {s.actions ? <Chip tone="ok">Fixes go to {s.actions.name}</Chip> : <Chip tone="warn">No Action endpoint</Chip>}
        {s.map.version ? <Chip>Map v{s.map.version}</Chip> : <Chip tone="warn">Map not built</Chip>}
      </div>

      <section className="panel">
        <div className="panel__head">
          <h2>Setup</h2>
          <Chip tone={s.done === s.of ? "ok" : "warn"}>
            {s.done} of {s.of} done
          </Chip>
          <span className="panel__meta">from its saved map</span>
        </div>
        <ol style={{ listStyle: "none", padding: 0, margin: 0 }}>
          {s.steps.map((x, k) => (
            <li key={x.label} className="row" style={{ flexWrap: "nowrap", alignItems: "flex-start", padding: "10px 0", borderTop: k ? "1px solid var(--line)" : 0 }}>
              {x.done ? (
                <Chip tone="ok" icon={false}>
                  <Icon name="check" size={12} />
                </Chip>
              ) : (
                <Chip tone="warn">{k + 1}</Chip>
              )}
              <span style={{ flex: 1 }}>
                <b>{x.label}</b>
                <br />
                <span className="hint">{x.text}</span>
              </span>
              {x === firstMapStep && (
                <button className="btn btn--sm" onClick={openMap}>
                  {s.map.version ? "Edit map" : "Build map"}
                </button>
              )}
            </li>
          ))}
        </ol>
        <p className="hint" style={{ marginTop: 8 }}>
          Every step is on the map; Ask Aegis in the map editor can help with them.
        </p>
      </section>

      <CodeRepositorySection p={p} e={e} />

      <section className="panel" style={{ marginTop: 16 }}>
        <div className="panel__head">
          <h2>How far Aegis may act</h2>
        </div>
        <div className="stack" style={{ gap: 8 }}>
          {modes.map(([m, d]) => (
            <Pick
              key={m}
              on={e.mode === m}
              disabled={!can.admin || (m === "autonomous" && !canAuto)}
              title={MODE[m] ?? m}
              hint={d}
              onPick={() => void change({ mode: m }, `Set ${e.key} to ${MODE[m]}?`, d)}
            />
          ))}
        </div>
      </section>
      <FixPath p={p} e={e} s={s} types={types} openMap={openMap} />
      <Watched e={e} s={s} types={types} watched={watched} openMap={openMap} />
      <EnvAgents p={p} e={e} />
    </>
  );
}

function FixPath({ p, e, s, types, openMap }: { p: Product; e: Environment; s: Setup; types: Record<string, ComponentType>; openMap: () => void }) {
  const a = s.actions;
  const v = (k: string) => (a ? String(a.values[k] ?? "") : "");
  const auth = v("auth");
  const target = a?.name ?? p.name;
  const actions = useQuery({ queryKey: ["actions", p.key], queryFn: () => fetchActions(p.key), staleTime: 300_000 });
  const steps: [string, string, ReactNode][] = [
    [
      "check",
      "Approved",
      e.mode === "autonomous"
        ? "Auto-tier actions approve themselves; the rest wait for a person (not the one who asked)."
        : e.mode === "shadow"
          ? "Observe: nothing is ever called; Aegis records what it would have run."
          : "A person approves, with a recent sign-in. Not the one who asked for it.",
    ],
    ["shield", "Checked again", "Just before the call: the kill switch, the mode, the agent not paused here, the action allowed, its precondition on the product."],
    ["key", "Signed", `A single-use token signed by Aegis, for this action and incident only${auth && auth !== "Signed token only" ? `, with ${auth.replace("Signed token + ", "an ")}` : ""}.`],
    [
      "send",
      `Sent to ${target}`,
      !a ? (
        "No Action endpoint on the map: approvals are recorded, nothing is called."
      ) : (
        <>
          {a.name} · <span className="mono">{v("url")}</span>
        </>
      ),
    ],
    ["check", "Verified", "Each action's own check (below). If it fails, the incident says so and the rollback is described."],
  ];
  const boxesOf = (kinds: string[]) => s.map.components.filter((c) => types[c.type]?.group === "monitored" && kinds.some((k) => kindsOf(c).has(k))).map((c) => c.name);
  const typeName = (k: string) => types[k]?.name ?? k;
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>How an approved fix reaches {target}</h2>
        {a ? <Chip tone="ok">Endpoint set</Chip> : <Chip tone="warn">No endpoint</Chip>}
      </div>
      <div className="row" style={{ alignItems: "stretch", flexWrap: "wrap", gap: 8 }}>
        {steps.map(([icon, title, text], k) => (
          <span key={title} style={{ display: "contents" }}>
            {k > 0 && (
              <span className="muted" style={{ alignSelf: "center" }}>
                →
              </span>
            )}
            <div className="inset" style={{ flex: 1, minWidth: 170 }}>
              <div className="row small" style={{ gap: 6 }}>
                <Icon name={icon} size={14} />
                <b>
                  {k + 1}. {title}
                </b>
              </div>
              <div className="hint" style={{ marginTop: 4 }}>
                {text}
              </div>
            </div>
          </span>
        ))}
      </div>

      <div className="grid2" style={{ marginTop: 12 }}>
        <div>
          <h3>The endpoint</h3>
          {a ? (
            <>
              <table className="kv">
                <tbody>
                  <tr>
                    <th scope="row">Box on the map</th>
                    <td>{a.name}</td>
                  </tr>
                  <tr>
                    <th scope="row">Base URL</th>
                    <td className="mono small">{v("url")}</td>
                  </tr>
                  <tr>
                    <th scope="row">Authentication</th>
                    <td>Aegis's signed token{auth && auth !== "Signed token only" ? ` + ${auth.replace("Signed token + ", "")}` : ""}</td>
                  </tr>
                  <tr>
                    <th scope="row">Timeout</th>
                    <td>{v("timeout_seconds") || "20"} s</td>
                  </tr>
                  <tr>
                    <th scope="row">Status</th>
                    <td>
                      <Chip tone={STATE_TONE[shownOf(a.status)]}>{MAP_STATE[shownOf(a.status)][0]}</Chip> <span className="hint">{a.reasons[0] ?? "Tested when the map was saved"}</span>
                    </td>
                  </tr>
                </tbody>
              </table>
              <div className="row" style={{ marginTop: 8 }}>
                <button className="btn btn--sm" onClick={openMap}>
                  Change it on the map
                </button>
              </div>
            </>
          ) : (
            <div className="empty">
              <b>No Action endpoint.</b>Add one on the map: approvals are still recorded, but nothing is called.
            </div>
          )}
        </div>
        <div>
          <h3>Every call is guarded</h3>
          <ul className="bul small">
            <li>The kill switch, under Governance, stops every call in every environment at once.</li>
            <li>The token is single-use and names this action and incident; the product rejects anything else.</li>
            <li>The same incident and step never runs twice (an idempotency key per attempt).</li>
            <li>Each call, its answer and its verification are written to the audit ledger.</li>
          </ul>
        </div>
      </div>

      <h3 style={{ marginTop: 12 }}>What each action calls and changes here</h3>
      {actions.isError ? (
        <Failed what={`${p.name}'s actions`} error={actions.error} />
      ) : !actions.data ? (
        <Loading what="the actions" />
      ) : !actions.data.length ? (
        <EmptyState bare title={`${p.name} has no actions yet.`} action={{ label: "Open the catalog", to: "/catalog" }}>
          Import its pack file under Catalog, or add its actions there.
        </EmptyState>
      ) : (
        <>
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Action</th>
                  <th scope="col">Call</th>
                  <th scope="col">Changes</th>
                  <th scope="col">Verified by</th>
                  <th scope="col">If it goes wrong</th>
                </tr>
              </thead>
              <tbody>
                {actions.data.map((x) => {
                  const b = boxesOf(x.affects);
                  return (
                    <tr key={x.code}>
                      <td>
                        <span className="mono">{x.code}</span> <b>{x.name}</b>
                      </td>
                      <td className="mono small">{a ? `POST ${v("url").replace(/\/$/, "")}/${x.code}` : <span className="muted">nothing: no endpoint</span>}</td>
                      <td className="small">
                        {b.length ? (
                          b.map((n) => (
                            <Chip key={n} tone="info">
                              {n}
                            </Chip>
                          ))
                        ) : (
                          <span className="muted">no {x.affects.map(typeName).join(" or ")} box on the map</span>
                        )}
                      </td>
                      <td className="small">{x.verification}</td>
                      <td className="small">{x.rollback}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <p className="hint" style={{ marginTop: 6 }}>
            From {p.name}'s Catalog and this environment's map. Which actions may run is the allow-list under Governance.
          </p>
        </>
      )}

      <h3 style={{ marginTop: 12 }}>Recent calls here</h3>
      <RecentCalls p={p} e={e} />
    </section>
  );
}

/** The action calls of the environment's latest incidents that ran something. */
function RecentCalls({ p, e }: { p: Product; e: Environment }) {
  const navigate = useNavigate();
  const incidents = useIncidents({ product: p.key, environment: e.key, scope: "environment", state: "all", limit: 50 }, 30_000);
  const ran = (incidents.data ?? []).filter((i) => RAN.has(i.outcome)).slice(0, 5);
  const runs = useQueries({ queries: ran.map((i) => ({ queryKey: ["incident", i.id, "runs"], queryFn: () => fetchRuns(i.id) })) });
  if (incidents.isError) return <Failed what="the incidents" error={incidents.error} />;
  if (!incidents.data || runs.some((r) => r.isLoading)) return <Loading what="the recent calls" />;
  const rows = ran
    .flatMap((i, k) => (runs[k]?.data ?? []).map((r) => ({ ...r, inc: i })))
    .sort((x, y) => (y.started_at ?? y.created_at).localeCompare(x.started_at ?? x.created_at))
    .slice(0, 5);
  if (!rows.length) return <p className="hint">No fix has been called in {e.key} yet.</p>;
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th scope="col">When</th>
            <th scope="col">Action</th>
            <th scope="col">Incident</th>
            <th scope="col">Result</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.id}>
              <td className="small">
                <Since iso={r.started_at ?? r.created_at} />
              </td>
              <td className="mono small">{r.action_code}</td>
              <td className="small">
                <a onClick={() => navigate(`/incident/${r.inc.id}`)}>{r.inc.incident_key}</a>
              </td>
              <td>
                <Chip tone={RUN_TONE[r.status] ?? "neutral"}>{r.status.replace(/_/g, " ")}</Chip>
                {(r.note ?? r.reason) && <span className="hint"> {r.note ?? r.reason}</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Watched({ e, s, types, watched, openMap }: { e: Environment; s: Setup; types: Record<string, ComponentType>; watched: Setup["boxes"]; openMap: () => void }) {
  const loose = s.map.unmapped_log_components;
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>What Aegis watches here</h2>
        <span className="panel__meta">from the saved map{s.map.version ? ` v${s.map.version}` : ""}</span>
        <span className="spacer" />
        <button className="btn btn--sm" onClick={openMap}>
          {s.map.version ? "Edit on the map" : "Build the map"}
        </button>
      </div>
      {watched.length ? (
        <>
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Box</th>
                  <th scope="col">Kind</th>
                  <th scope="col">Status</th>
                  <th scope="col">Signal</th>
                  <th scope="col">Owner</th>
                </tr>
              </thead>
              <tbody>
                {watched.map((c) => {
                  const shown = shownOf(c.status);
                  const names = list(c.values.components);
                  return (
                    <tr key={c.id}>
                      <td>
                        <b>{c.name}</b>
                      </td>
                      <td className="small">{types[c.type]?.name ?? c.type}</td>
                      <td>
                        <Chip tone={STATE_TONE[shown]}>{MAP_STATE[shown][0]}</Chip>
                      </td>
                      <td className="small">
                        {c.reasons[0] ? (
                          c.reasons[0]
                        ) : names.length ? (
                          <>
                            Log names <span className="mono">{names.join(", ")}</span>
                          </>
                        ) : (
                          <span className="muted">none</span>
                        )}
                      </td>
                      <td className="small">
                        {c.values.owner ? String(c.values.owner) : types[c.type]?.group === "monitored" && <span className="muted">default: {s.owner ?? "none"}</span>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {!!loose.length && (
            <p className="hint" style={{ marginTop: 8 }}>
              {loose.length} log name{loose.length > 1 ? "s" : ""} seen here {loose.length > 1 ? "are" : "is"} on no box: <span className="mono">{loose.join(", ")}</span>. Place{" "}
              {loose.length > 1 ? "them" : "it"} on the map.
            </p>
          )}
        </>
      ) : (
        <EmptyState bare title="Nothing yet." action={{ label: "Open the System Map", to: "/map" }}>
          {e.key}'s map is empty, so Aegis watches nothing here.
        </EmptyState>
      )}
    </section>
  );
}

export function EnvAgents({ p, e }: { p: Product; e: Environment }) {
  const navigate = useNavigate();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const controls = useQueries({
    queries: ENV_AGENTS.map(([k]) => ({ queryKey: ["agents", k, "controls"], queryFn: () => api<AgentControl[]>(`/api/v1/agents/${k}/controls`), enabled: can.stop })),
  });
  const pausedHere = (k: number) => !!controls[k]?.data?.some((c) => c.product === p.key && c.environment === e.key && c.paused);
  const toggle = async (k: number) => {
    const [key, name] = ENV_AGENTS[k] ?? [];
    if (!key) return;
    const paused = pausedHere(k);
    const reason = await ask({
      title: paused ? `Resume the ${name} in ${e.key}?` : `Pause the ${name} in ${e.key}?`,
      body: paused ? "Incidents it held are re-evaluated, highest priority first." : "It holds at once; the other agents carry on.",
      reason: "Reason",
      ok: paused ? "Resume" : "Pause here",
      tone: paused ? "primary" : "bad",
    });
    if (reason === null) return;
    try {
      const body = { product: p.key, environment: e.key, reason };
      if (paused) await withFreshSignIn(() => post(`/api/v1/agents/${key}:resume`, body));
      else await post(`/api/v1/agents/${key}:pause`, body);
      toast(`${name} ${paused ? "resumed" : "paused"} in ${e.key}.`, paused ? "ok" : "warn");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["agents", key, "controls"] });
    }
  };
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>
          <Icon name="pause" /> Agents in {e.key}
        </h2>
        <span className="panel__meta">pausing: Admin, Operator, OnCall, SecOps · resuming: Admin, recent sign-in</span>
      </div>
      {!can.stop ? (
        <p className="hint">Your role can't see agent controls. Admin, Operator, OnCall and SecOps can.</p>
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <tbody>
              {ENV_AGENTS.map(([key, name, what], k) => {
                const c = controls[k];
                const paused = pausedHere(k);
                return (
                  <tr key={key}>
                    <td>
                      <b>{name}</b>
                      <span className="sub">{what}</span>
                    </td>
                    <td>{c?.isError ? <Chip tone="bad">Couldn't read</Chip> : !c?.data ? <Chip>…</Chip> : paused ? <Chip tone="warn">Paused here</Chip> : <Chip tone="ok">Running</Chip>}</td>
                    <td className="num">
                      {paused ? (
                        <button className="btn btn--sm" onClick={() => void toggle(k)} disabled={!can.admin} title={can.admin ? undefined : "Only an Admin can resume"}>
                          Resume
                        </button>
                      ) : (
                        <button className="btn btn--sm btn--bad" onClick={() => void toggle(k)} disabled={!c?.data}>
                          Pause here
                        </button>
                      )}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <p className="hint" style={{ marginTop: 8 }}>
        Each agent's AI model is chosen once for every environment, under <a onClick={() => navigate("/agents/ai-models")}>Agents &amp; AI Models</a>. The kill switch under Governance stops actions everywhere.
      </p>
    </section>
  );
}
