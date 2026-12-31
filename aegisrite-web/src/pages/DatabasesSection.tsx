/* System Health > Services & Probes: the databases Aegis checks for the selected environment, one card each. */

import { useQuery } from "@tanstack/react-query";
import { api, qs } from "../api/client";
import { useHere } from "../console";
import { Chip, Failed, Icon, rel, type Tone } from "../ui/kit";

export interface DbSample {
  at: string;
  response_ms: number | null;
  sessions_pct: number | null;
  ok: boolean;
}
export interface DbCheck {
  id: string;
  name: string;
  engine: string;
  deep: boolean;
  status: "ok" | "slow" | "pool_high" | "down" | "waiting";
  last_at: string | null;
  connect_ms: number | null;
  query_ms: number | null;
  response_ms: number | null;
  usual_ms: number | null;
  ratio: number | null;
  sessions_used: number | null;
  sessions_max: number | null;
  sessions_pct: number | null;
  /** Of the server sessions, those of the login Aegis signs in with. */
  own_sessions?: number | null;
  detail: string | null;
  /** Why connection use can't be read, and what to grant; null when it can be or isn't meant to be. */
  sessions_note?: string | null;
  series: DbSample[];
}

const STATUS: Record<DbCheck["status"], { tone: Tone; label: string }> = {
  ok: { tone: "ok", label: "Healthy" },
  slow: { tone: "warn", label: "Slow" },
  pool_high: { tone: "warn", label: "Connections high" },
  down: { tone: "bad", label: "Down" },
  waiting: { tone: "neutral", label: "Waiting for the first check" },
};
/** Connection use at or above this share of the limit is shown in amber. */
export const POOL_HIGH_PCT = 85;

const ms = (v: number) => `${Math.round(v)} ms`;

/** The databases for the selected application and environment. Shows nothing at all when there are none. */
export function DatabasesSection() {
  const { product, env } = useHere();
  const scope = { product: product.key, environment: env.key };
  const q = useQuery({ queryKey: ["health", "databases", scope], queryFn: () => api<DbCheck[]>(`/api/v1/health/databases${qs(scope)}`), refetchInterval: 30_000 });
  if (q.isError) return <Failed what="databases" error={q.error} />;
  if (!q.data?.length) return null;
  return (
    <section className="db-section" aria-label="Databases">
      <h3>Databases</h3>
      <div className="db-grid">
        {q.data.map((d) => (
          <DatabaseCard key={d.id} db={d} />
        ))}
      </div>
    </section>
  );
}

export function DatabaseCard({ db }: { db: DbCheck }) {
  const st = STATUS[db.status] ?? STATUS.waiting;
  const flag = db.status === "down" ? " panel--flag-bad" : db.status === "slow" || db.status === "pool_high" ? " panel--flag-warn" : "";
  const slower = db.ratio !== null && db.ratio >= 2;
  const times = [db.connect_ms !== null ? `connect ${ms(db.connect_ms)}` : null, db.query_ms !== null ? `query ${ms(db.query_ms)}` : null].filter(Boolean);
  const pct =
    db.sessions_used !== null && db.sessions_max !== null ? (db.sessions_pct ?? (db.sessions_max > 0 ? (db.sessions_used / db.sessions_max) * 100 : 0)) : null;
  const high = pct !== null && pct >= POOL_HIGH_PCT;
  return (
    <div className={`panel db-card${flag}`} data-status={db.status}>
      <div className="row db-card__head">
        <b>{db.name}</b>
        <Chip>{db.engine}</Chip>
        <Chip tone={st.tone} className="db-card__status">
          {st.label}
        </Chip>
      </div>
      <div>
        <div className="db-big">{db.response_ms !== null ? ms(db.response_ms) : "—"}</div>
        <div className="db-sub">
          {db.usual_ms !== null && <span>usually {ms(db.usual_ms)}</span>}
          {slower && <b className="db-amber">about {db.ratio! < 10 ? Number(db.ratio!.toFixed(1)) : Math.round(db.ratio!)} times usual</b>}
        </div>
        {times.length > 0 && <div className="db-small">{times.join(" · ")}</div>}
      </div>
      {pct !== null ? (
        <div>
          <div className="db-bar" role="progressbar" aria-label="Server sessions (all users)" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(pct)}>
            <div className={`db-bar__fill${high ? " is-high" : ""}`} style={{ width: `${Math.min(100, Math.max(0, pct))}%` }} />
          </div>
          <div className={`db-small${high ? " db-amber" : ""}`}>
            {db.sessions_used} of {db.sessions_max} server sessions (all users) ({Math.round(pct)}%)
          </div>

        </div>
      ) : (
        db.sessions_note ? (
        <div className="db-note" role="note">
          <Icon name="info" size={14} />
          <span>{db.sessions_note}</span>
        </div>
      ) : (
        <div className="db-small muted">{db.deep ? "Connection use couldn't be read on the last check." : `Connection use isn't read for ${db.engine}.`}</div>
      )
      )}
      {db.own_sessions != null && (
        <div className="db-small" data-testid="own-sessions">
          app login's own sessions: <b>{db.own_sessions}</b>
        </div>
      )}
      {db.detail && <div className="db-detail">{db.detail}</div>}
      <DbSparkline series={db.series} usual={db.usual_ms} />
      <div className="db-small muted">{db.last_at ? `Checked ${rel(db.last_at)}` : "Not checked yet"}</div>
    </div>
  );
}

const W = 240;
const H = 44;
const PAD = 3;

/** A small line-and-area chart of the response times, oldest first. A check with no reading breaks the line. */
export function DbSparkline({ series, usual }: { series: DbSample[]; usual: number | null }) {
  if (!series.length) return null;
  const values = series.map((p) => p.response_ms).filter((v): v is number => v !== null);
  const top = Math.max(1, ...values, usual ?? 0) * 1.1;
  const x = (i: number) => (series.length === 1 ? W / 2 : PAD + (i * (W - 2 * PAD)) / (series.length - 1));
  const y = (v: number) => PAD + (1 - v / top) * (H - 2 * PAD);
  const base = H - PAD;
  const pt = (p: { i: number; v: number }) => `${x(p.i).toFixed(1)} ${y(p.v).toFixed(1)}`;

  // Runs of consecutive readings; a missing reading ends the run.
  const runs: { i: number; v: number }[][] = [[]];
  series.forEach((p, i) => {
    if (p.response_ms === null) {
      if (runs[runs.length - 1]!.length) runs.push([]);
    } else runs[runs.length - 1]!.push({ i, v: p.response_ms });
  });
  const real = runs.filter((r) => r.length);
  const multi = real.filter((r) => r.length > 1);
  const lines = multi.map((r) => "M" + r.map(pt).join(" L"));
  const areas = multi.map((r) => `M${x(r[0]!.i).toFixed(1)} ${base} L${r.map(pt).join(" L")} L${x(r[r.length - 1]!.i).toFixed(1)} ${base} Z`);
  const dots = real.filter((r) => r.length === 1).map((r) => r[0]!);
  const failed = series.flatMap((p, i) => (p.ok ? [] : [i]));

  const n = series.length;
  const label = values.length
    ? `Response time over the last ${n} check${n === 1 ? "" : "s"}: lowest ${ms(Math.min(...values))}, highest ${ms(Math.max(...values))}, latest ${ms(values[values.length - 1]!)}.${failed.length ? ` ${failed.length} failed.` : ""}`
    : `No response time was recorded in the last ${n} check${n === 1 ? "" : "s"}.`;
  return (
    <svg className="db-spark" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={label}>
      <title>{label}</title>
      {usual !== null && <line className="db-spark__usual" x1={0} x2={W} y1={y(usual)} y2={y(usual)} />}
      {areas.map((d, i) => (
        <path key={`a${i}`} className="db-spark__area" d={d} />
      ))}
      {lines.map((d, i) => (
        <path key={`l${i}`} className="db-spark__line" d={d} />
      ))}
      {dots.map((p) => (
        <circle key={p.i} className="db-spark__dot" cx={x(p.i)} cy={y(p.v)} r={2.5} />
      ))}
      {failed.map((i) => (
        <line key={`f${i}`} className="db-spark__fail" x1={x(i)} x2={x(i)} y1={base - 6} y2={base} />
      ))}
    </svg>
  );
}
