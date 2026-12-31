/* System Health (the prototype's health): the AI commentary, the live log stream, log patterns, data freshness and
   services, each from its own endpoint for the selected environment. */

import { memo, useEffect, useMemo, useRef, useState, type ReactElement } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import { api, apiMaybe, post, qs } from "../api/client";
import { fetchMap } from "../api/maps";
import { useHere } from "../console";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, rel, stamp, type Tone } from "../ui/kit";
import { EnvLogsBanner, unreachableSource, useServices } from "../ui/LogsUnreachable";
import { LogsNotReadBanner, LogsNotReadEmpty, useLogsNotRead } from "../ui/LogsNotRead";
import { usePrefs } from "../ui/prefs";
import { resolveRange, TimeRangePicker, zoneOf, type RangeExpr } from "../ui/TimeRangePicker";
import { useOverlays } from "../ui/overlays";
import { AegisPlatformSection } from "./AegisPlatformSection";
import { DatabasesSection } from "./DatabasesSection";
import { ProbesSection } from "./ProbesSection";

interface Commentary {
  status: "written" | "unavailable" | "paused";
  text: string | null;
  highlights: string[];
  model: string | null;
  reason: string | null;
  created_at: string;
}
interface LogLine {
  id: string;
  time: string;
  level: string | null;
  component: string;
  entity: string | null;
  request_id: string | null;
  text: string;
}
interface Pattern {
  template_id: string;
  component: string;
  template: string;
  status: "NEW" | "UP" | "SAME";
  last_hour: number;
  last_24h: number;
  normal_24h: number | null;
  /** A person decided it is noise: still counted, never an incident until unmuted. */
  muted?: boolean;
}
interface Freshness {
  configured: boolean;
  tables: { entity: string; status: "waiting" | "on_time" | "late" | "overdue"; last_load_at: string | null; every_minutes: number; grace_minutes: number; late_minutes: number | null }[];
}

const TABS: [string, string][] = [
  ["commentary", "AI Commentary"],
  ["stream", "Log Stream"],
  ["patterns", "Log Patterns"],
  ["freshness", "Data Freshness"],
  ["services", "Services & Probes"],
];

export function Health() {
  const { product, env } = useHere();
  const navigate = useNavigate();
  const raw = useParams().tab ?? "commentary";
  const tab = TABS.some(([id]) => id === raw) ? raw : "commentary";
  return (
    <>
      <div className="page-head">
        <h1>System Health</h1>
      </div>
      <p className="lede">What {env.key}'s logs and services look like right now, and what the AI makes of it.</p>
      <EnvLogsBanner product={product.key} env={env.key} />
      {/* The log tabs say it in place of their empty content. */}
      {tab !== "stream" && tab !== "patterns" && <LogsNotReadBanner product={product.key} productName={product.name} env={env.key} />}
      <div className="tabs">
        {TABS.map(([id, label]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/health/${id}`)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "commentary" && <CommentaryTab />}
      {tab === "stream" && <ReadsLogs>{() => <StreamTab />}</ReadsLogs>}
      {tab === "patterns" && <ReadsLogs>{() => <PatternsTab />}</ReadsLogs>}
      {tab === "freshness" && <FreshnessTab />}
      {tab === "services" && <ServicesTab />}
    </>
  );
}

/** Log pages say plainly when the environment's map gives Aegis no log source, or when it has one but the application
    has no log mapping yet (so no line is read). */
function ReadsLogs({ children }: { children: () => ReactElement }) {
  const { product, env } = useHere();
  const map = useQuery({ queryKey: ["maps", product.key, env.key], queryFn: () => fetchMap(product.key, env.key) });
  const reads = (map.data?.readiness ?? []).some((r) => r.need === "log" && r.given_by.length > 0);
  const notRead = useLogsNotRead(product.key, env.key);
  if (map.data && !reads)
    return (
      <Empty icon="db" title={`Aegis reads no logs for ${env.key} yet.`} action={{ label: "Open the System Map", to: "/map" }}>
        Add a Loki box to its System Map, test it and save; lines arrive within seconds.
      </Empty>
    );
  if (notRead) return <LogsNotReadEmpty productName={product.name} env={env.key} />;
  return children();
}

/** The selected application and environment as query parameters. */
const useScopeParams = () => {
  const { product, env } = useHere();
  return { product: product.key, environment: env.key };
};

/** How often, and for how long, the page looks for the commentary it asked for. */
export const REFRESH_POLL_MS = 1500;
const REFRESH_WAIT_MS = 90_000;

export function CommentaryTab() {
  const s = useScopeParams();
  const { can } = useSession();
  const { toast } = useOverlays();
  const queries = useQueryClient();
  const [refreshing, setRefreshing] = useState(false);
  const key = ["health", "commentary", s];
  const q = useQuery({ queryKey: key, queryFn: () => apiMaybe<Commentary>(`/api/v1/health/commentary${qs(s)}`), refetchInterval: 60_000 });

  /** Ask the Assistant agent for a new commentary now, then show it as soon as it is written. */
  const refresh = async () => {
    setRefreshing(true);
    try {
      const asked = await post<{ already_running: boolean; previous_at: string | null }>(`/api/v1/health/commentary:refresh${qs(s)}`);
      const before = asked.previous_at ? new Date(asked.previous_at).getTime() : 0;
      const until = Date.now() + REFRESH_WAIT_MS;
      while (Date.now() < until) {
        await new Promise((r) => setTimeout(r, REFRESH_POLL_MS));
        const next = await apiMaybe<Commentary>(`/api/v1/health/commentary${qs(s)}`);
        if (next && new Date(next.created_at).getTime() > before) {
          queries.setQueryData(key, next);
          toast(next.status === "written" ? "Commentary refreshed." : `The ${AGENT_NAMES.assistant} couldn't write one: ${next.reason ?? next.status}.`, next.status === "written" ? "ok" : "warn");
          return;
        }
      }
      toast(`The ${AGENT_NAMES.assistant} hasn't finished yet. The new commentary appears here when it has.`, "info");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setRefreshing(false);
    }
  };
  const refreshButton = (
    <button
      className={`btn btn--sm ${refreshing ? "is-busy" : ""}`}
      onClick={() => void refresh()}
      disabled={!can.manage || refreshing}
      title={can.manage ? `Have the ${AGENT_NAMES.assistant} write a new commentary now, from the facts as they are` : "Admins and Operators ask for a new commentary"}
    >
      <Icon name="refresh" size={14} /> {refreshing ? "Refreshing…" : "Refresh"}
    </button>
  );

  if (q.isError) return <Failed what="the commentary" error={q.error} />;
  if (q.isLoading) return <Loading what="the commentary" />;
  const c = q.data;
  if (!c)
    return (
      <Empty title="No commentary yet.">
        The {AGENT_NAMES.assistant} writes one every 30 minutes when {s.environment} has lines or open incidents.
        <div style={{ marginTop: 12 }}>{refreshButton}</div>
      </Empty>
    );
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="sparkles" /> How {s.environment} is doing
        </h2>
        <Chip tone={c.status === "written" ? "ai" : "warn"}>{c.status === "written" ? "AI" : c.status === "paused" ? "Paused" : "Unavailable"}</Chip>
        <span className="panel__meta">
          {AGENT_NAMES.assistant} · {c.model ?? "no model"} · {rel(c.created_at)}
        </span>
        <span className="spacer" />
        {refreshButton}
      </div>
      {c.status === "written" ? (
        <>
          <div className="ai-block">{c.text}</div>
          {c.highlights.length > 0 && (
            <>
              <h3>Worth a look</h3>
              <ul className="bul small">
                {c.highlights.map((h) => (
                  <li key={h}>{h}</li>
                ))}
              </ul>
            </>
          )}
        </>
      ) : (
        <div className="banner banner--warn">
          <Icon name="alert" size={18} />
          <div className="banner__body">No commentary: {c.reason ?? c.status}. Aegis writes nothing in its place.</div>
        </div>
      )}
      <p className="hint">
        Written from facts only (incidents, approvals, log patterns, services), never raw lines. Written again when something changes, or when an Admin or Operator presses Refresh.
      </p>
    </section>
  );
}

interface LogPage {
  lines: LogLine[];
  next_after_id: string | null;
  older_before_id: string | null;
  /** On a range's first page: how many lines the whole range holds, with the same filters. */
  total?: number | null;
  kept_hours: number;
}

/** Lines per page when reading a range; "Load older" fetches the next page back. */
const RANGE_PAGE = 500;
/** The most lines one view holds (like Grafana's line limit): past it the page slows, so it asks for a narrower range. */
export const MAX_RANGE_LINES = 5000;
/** 6030 as "6,030". */
const count = (n: number) => n.toLocaleString("en-US");

/** The lines, newest first. Built again only when the lines change, not on every render of the page around them. */
const LogRows = memo(function LogRows({ lines }: { lines: LogLine[] }) {
  return (
    <ol className="term">
      {[...lines].reverse().map((l) => (
        <li key={l.id}>
          <span>{stamp(l.time)}</span>
          <span className={`lv-${(l.level ?? "").toUpperCase()}`}>{(l.level ?? "-").toUpperCase()}</span>
          <span>{l.component}</span>
          <span>{l.text}</span>
        </li>
      ))}
    </ol>
  );
});
const DEFAULT_RANGE: RangeExpr = { from: "now-1h", to: "now" };

/** The log stream, like Grafana's Explore: a time range (quick, or From/To with a calendar) read with Run query, or
    Live, which follows new lines every 2 seconds. Both use the Component, Level and Search filters. */
export function StreamTab() {
  const s = useScopeParams();
  const { timeZone } = usePrefs();
  const [component, setComponent] = useState("");
  const [level, setLevel] = useState("");
  const [q, setQ] = useState("");
  const [range, setRange] = useState<RangeExpr>(DEFAULT_RANGE);
  const [live, setLive] = useState(true);
  // Bumped by Run query, a new range, or a filter change while not live: each one reads the range again.
  const [run, setRun] = useState(0);
  const [lines, setLines] = useState<LogLine[]>([]);
  const [error, setError] = useState<unknown>(null);
  const [keptHours, setKeptHours] = useState<number | null>(null);
  // The range as last read (its two ends), and the id to page back from (null at its start).
  const [window_, setWindow] = useState<{ since: string; until: string } | null>(null);
  const [older, setOlder] = useState<string | null>(null);
  const [total, setTotal] = useState<number | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const after = useRef<string | null>(null);
  const filters = JSON.stringify({ ...s, component, level, q });
  const params = { ...s, component: component || undefined, level: level || undefined, q: q || undefined };

  // Live: start following (new filters start afresh); then every 2 seconds only the lines after the last one.
  // Stopping Live keeps the lines on screen.
  useEffect(() => {
    if (!live) return;
    after.current = null;
    setLines([]);
    setOlder(null);
    setTotal(null);
    setWindow(null);
    let stop = false;
    const tick = async () => {
      if (stop) return;
      try {
        const got = await api<LogPage>(`/api/v1/health/logs${qs({ ...params, after_id: after.current ?? undefined, limit: 200 })}`);
        if (stop) return;
        setError(null);
        setKeptHours(got.kept_hours);
        if (got.lines.length) setLines((old) => [...old, ...got.lines].slice(-500));
        if (got.next_after_id) after.current = got.next_after_id;
      } catch (err) {
        if (!stop) setError(err);
      }
    };
    void tick();
    const timer = window.setInterval(() => void tick(), 2000);
    return () => {
      stop = true;
      window.clearInterval(timer);
    };
  }, [filters, live]);

  // A filter changed while showing a range: read the range again with it.
  const firstFilters = useRef(true);
  useEffect(() => {
    if (firstFilters.current) {
      firstFilters.current = false;
      return;
    }
    if (!live) setRun((n) => n + 1);
  }, [filters]);

  // Run query: the range's newest page, its relative ends ("now-6h") read as of this moment.
  useEffect(() => {
    if (run === 0) return;
    const got = resolveRange(range, new Date(), zoneOf(timeZone));
    if ("error" in got) {
      setError(new Error(got.error));
      return;
    }
    const span = { since: got.since.toISOString(), until: got.until.toISOString() };
    let stop = false;
    setLoading(true);
    void (async () => {
      try {
        const page = await api<LogPage>(`/api/v1/health/logs${qs({ ...params, ...span, limit: RANGE_PAGE })}`);
        if (stop) return;
        setError(null);
        setKeptHours(page.kept_hours);
        setWindow(span);
        setLines(page.lines);
        setOlder(page.older_before_id);
        setTotal(page.total ?? null);
      } catch (err) {
        if (!stop) setError(err);
      } finally {
        if (!stop) setLoading(false);
      }
    })();
    return () => {
      stop = true;
    };
  }, [run]);

  const runQuery = () => {
    setLive(false);
    setRun((n) => n + 1);
  };
  const applyRange = (next: RangeExpr) => {
    setRange(next);
    runQuery();
  };

  const loadOlder = async () => {
    if (!older || !window_) return;
    setLoadingOlder(true);
    try {
      const got = await api<LogPage>(`/api/v1/health/logs${qs({ ...params, ...window_, before_id: older, limit: RANGE_PAGE })}`);
      setError(null);
      setLines((old) => [...got.lines, ...old]);
      setOlder(got.older_before_id);
    } catch (err) {
      setError(err);
    } finally {
      setLoadingOlder(false);
    }
  };

  const components = useMemo(() => [...new Set(lines.map((l) => l.component))].sort(), [lines]);
  const atCap = lines.length >= MAX_RANGE_LINES;
  const kept = keptHours === null ? null : keptHours % 24 === 0 ? `${keptHours / 24} day${keptHours === 24 ? "" : "s"}` : `${keptHours} hours`;
  return (
    <>
      <div className="filters" style={{ position: "relative" }}>
        <label className="field">
          Component{" "}
          <select className="ctl" value={component} onChange={(e) => setComponent(e.target.value)}>
            <option value="">All</option>
            {[...new Set([...components, component].filter(Boolean))].map((c) => (
              <option key={c}>{c}</option>
            ))}
          </select>
        </label>
        <label className="field">
          Level{" "}
          <select className="ctl" value={level} onChange={(e) => setLevel(e.target.value)}>
            <option value="">All</option>
            <option value="error">ERROR</option>
            <option value="warn">WARN</option>
            <option value="info">INFO</option>
          </select>
        </label>
        <label className="field" style={{ flex: 1 }}>
          Search{" "}
          <input className="ctl" placeholder="table, text, request id" defaultValue={q} onKeyDown={(e) => e.key === "Enter" && setQ((e.target as HTMLInputElement).value.trim())} onBlur={(e) => setQ(e.target.value.trim())} />
        </label>
        <TimeRangePicker value={range} onApply={applyRange} keptHours={keptHours} dim={live} />
        <button className={`btn btn--primary ${loading ? "is-busy" : ""}`} onClick={runQuery} disabled={loading} title="Read the time range with these filters">
          <Icon name="refresh" /> Run query
        </button>
        <button className={`btn ${live ? "is-live" : ""}`} onClick={() => setLive(!live)} aria-pressed={live} title={live ? "Stop following new lines (they stay on screen)" : "Follow new lines as they arrive"}>
          {live ? <span className="live-dot" aria-hidden="true" /> : <Icon name="play" />} Live
        </button>
      </div>
      {!!error && <Failed what="the log lines" error={error} />}
      {lines.length ? (
        <>
          <LogRows lines={lines} />
          {window_ && (
            <div className="filters" style={{ marginTop: 8 }}>
              <span className="small">
                {!older
                  ? `All ${count(lines.length)} line${lines.length === 1 ? "" : "s"} in this range, newest first`
                  : `${count(lines.length)}${total !== null ? ` of ${count(total)}` : ""} lines in this range, newest first, back to ${stamp(lines[0]?.time)}`}
                {older && atCap && ". That's the most one view shows: narrow the time range or add a filter to see older lines."}
              </span>
              {older && !atCap && (
                <button className={`btn btn--sm ${loadingOlder ? "is-busy" : ""}`} onClick={() => void loadOlder()} disabled={loadingOlder}>
                  {loadingOlder ? "Loading…" : "Load older"}
                </button>
              )}
            </div>
          )}
        </>
      ) : (
        !error &&
        (live ? (
          <Empty title="No lines yet.">Lines appear here as the signals service reads them.</Empty>
        ) : window_ ? (
          <Empty title="No lines in this time range.">Try a longer time range, or clear the filters.</Empty>
        ) : loading ? (
          <Loading what="the log lines" />
        ) : (
          <Empty title="Live is stopped.">Pick a time range and press Run query, or press Live to follow new lines.</Empty>
        ))
      )}
      <p className="hint" style={{ marginTop: 8 }}>
        Redacted lines as the signals service read them from Loki.{" "}
        {live
          ? "Live: new lines arrive every 2 seconds. Press Run query to read the time range instead."
          : window_
            ? `Showing ${stamp(window_.since)} to ${stamp(window_.until)}. Press Run query to read it again, or Live to follow new lines.`
            : ""}
        {kept && ` Aegis keeps the last ${kept} of lines; older ones are only in Loki.`}
      </p>
    </>
  );
}

const PATTERN_TONE: Record<string, Tone> = { NEW: "bad", UP: "warn", SAME: "neutral" };

export function PatternsTab() {
  const s = useScopeParams();
  const { can } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const q = useQuery({ queryKey: ["health", "patterns", s], queryFn: () => api<Pattern[]>(`/api/v1/health/patterns${qs(s)}`), refetchInterval: 60_000 });
  const toggle = async (p: Pattern) => {
    const mute = !p.muted;
    const reason = await ask({
      title: mute ? "Mute this error pattern?" : "Unmute this error pattern?",
      body: mute
        ? "It stays counted here, but never opens an incident again until someone unmutes it."
        : "If it is still new, its next lines open an incident.",
      reason: "Reason",
      ok: mute ? "Mute" : "Unmute",
      tone: mute ? "bad" : "primary",
    });
    if (reason === null) return;
    try {
      await post(`/api/v1/health/patterns:${mute ? "mute" : "unmute"}`, { ...s, component: p.component, template_id: p.template_id, reason });
      toast(mute ? "Muted: it won't open incidents." : "Unmuted.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["health", "patterns", s] });
    }
  };
  if (q.isError) return <Failed what="log patterns" error={q.error} />;
  if (!q.data) return <Loading what="log patterns" />;
  if (!q.data.length) return <Empty icon="check" title="No warn or error patterns today.">Nothing noisy in the logs. Patterns appear here when warnings or errors repeat.</Empty>;
  return (
    <div className="tbl-wrap">
      <table className="tbl">
        <thead>
          <tr>
            <th scope="col">Status</th>
            <th scope="col">Template</th>
            <th scope="col">Component</th>
            <th scope="col">Signature</th>
            <th scope="col" className="num">Last hour / 24 h · normal</th>
            {can.manage && <th scope="col" />}
          </tr>
        </thead>
        <tbody>
          {q.data.map((p) => (
            <tr key={p.template_id}>
              <td>
                <Chip tone={PATTERN_TONE[p.status] ?? "neutral"}>{p.status}</Chip> {p.muted && <Chip tone="neutral">muted</Chip>}
              </td>
              <td className="mono small">{p.template_id.slice(0, 8)}</td>
              <td className="small">{p.component}</td>
              <td className="mono small">{p.template}</td>
              <td className="num mono">
                {p.last_hour} / {p.last_24h} · {p.normal_24h == null ? "new" : Math.round(p.normal_24h)}
              </td>
              {can.manage && (
                <td>
                  <button className="btn btn--sm" onClick={() => void toggle(p)} title={p.muted ? "Let it open incidents again" : "It is noise: never open an incident for it"}>
                    {p.muted ? "Unmute" : "Mute"}
                  </button>
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const FRESH_TONE: Record<string, Tone> = { on_time: "ok", waiting: "info", late: "warn", overdue: "bad" };

function FreshnessTab() {
  const s = useScopeParams();
  const q = useQuery({ queryKey: ["health", "freshness", s], queryFn: () => api<Freshness>(`/api/v1/health/freshness${qs(s)}`), refetchInterval: 60_000 });
  if (q.isError) return <Failed what="data freshness" error={q.error} />;
  if (!q.data) return <Loading what="data freshness" />;
  if (!q.data.configured) return <Empty title="Nothing is scheduled." action={{ label: "Open Catalog, Freshness", to: "/catalog/freshness" }}>No table has an expected load interval yet. An Admin lists them under Catalog, Freshness.</Empty>;
  return (
    <>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Table</th>
              <th scope="col">Status</th>
              <th scope="col">Last good sync</th>
              <th scope="col">Expected every</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            {q.data.tables.map((f) => {
              const age = f.last_load_at ? Math.round((Date.now() - new Date(f.last_load_at).getTime()) / 60000) : null;
              return (
                <tr key={f.entity}>
                  <td className="mono">{f.entity}</td>
                  <td>
                    <Chip tone={FRESH_TONE[f.status] ?? "neutral"}>{f.status.replace("_", " ")}</Chip>
                  </td>
                  <td>{age == null ? "never" : `${age}m ago`}</td>
                  <td>{f.every_minutes}m</td>
                  <td style={{ width: 180 }}>
                    <div className="bar">
                      <i style={{ width: `${age == null ? 100 : Math.min(100, (age / f.every_minutes) * 50)}%`, background: age == null || age > f.every_minutes ? "var(--bad)" : "var(--brand-fill)" }} />
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <p className="hint" style={{ marginTop: 8 }}>
        From the application's load records and the signals service's freshness check.
      </p>
    </>
  );
}

const SERVICE_TONE: Record<string, Tone> = { up: "ok", logging: "ok", starting: "info", degraded: "warn", errors: "warn", quiet: "neutral", silent: "warn", down: "bad", unknown: "neutral" };

function ServicesTab() {
  return (
    <>
      <AegisPlatformSection />
      <ProbesSection />
      <DatabasesSection />
      <ServicesList />
    </>
  );
}

function ServicesList() {
  const s = useScopeParams();
  const q = useServices(s);
  if (q.isError) return <Failed what="services" error={q.error} />;
  if (!q.data) return <Loading what="services" />;
  // An unreachable log source is the banner above, not a card among the others.
  const cards = q.data.filter((x) => x !== unreachableSource(q.data));
  if (!q.data.length) return <Empty title="No services seen yet." action={{ label: "Open the System Map", to: "/map" }}>Services appear once Aegis reads their logs or probes them.</Empty>;
  if (!cards.length) return null;
  return (
    <div className="kpis">
      {cards.map((x) => (
        <div key={`${x.kind}-${x.name}`} className="kpi">
          <div className="row">
            <Chip tone={SERVICE_TONE[x.state] ?? "neutral"}>{x.state.charAt(0).toUpperCase() + x.state.slice(1)}</Chip>
          </div>
          <div style={{ marginTop: 8, fontWeight: 600 }}>{x.name}</div>
          <div className="kpi__label">{x.detail}</div>
        </div>
      ))}
    </div>
  );
}
