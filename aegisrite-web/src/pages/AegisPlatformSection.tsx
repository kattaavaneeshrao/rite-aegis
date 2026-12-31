/* System Health > Services & Probes, at the top: Aegis's own platform. Its database is not part of any application's
   environment, so it is shown here, not on a System Map. Only Admins can read it. */

import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { useSession } from "../session";
import { Chip, Failed, rel, type Tone } from "../ui/kit";

export interface AegisDatabase {
  status: "ok" | "warn" | "down";
  reasons: string[];
  checked_at: string;
  round_trip_ms: number | null;
  version: string | null;
  size_bytes: number | null;
  connections_used: number | null;
  connections_max: number | null;
  longest_query_seconds: number | null;
  longest_transaction_seconds: number | null;
  oldest_idle_in_transaction_seconds: number | null;
  replicas: number | null;
  schema_current: string | null;
  schema_head: string | null;
}

const STATUS: Record<AegisDatabase["status"], { tone: Tone; label: string; plain: string }> = {
  ok: { tone: "ok", label: "Healthy", plain: "Aegis's own database is working normally." },
  warn: { tone: "warn", label: "Needs attention", plain: "Aegis's own database is working, but something needs a look." },
  down: { tone: "bad", label: "Down", plain: "Aegis cannot use its own database properly. Aegis itself may not work until this is fixed." },
};

export function formatBytes(n: number): string {
  if (n < 1024 * 1024) return `${Math.max(1, Math.round(n / 1024))} KB`;
  if (n < 1024 ** 3) return `${(n / 1024 ** 2).toFixed(1)} MB`;
  return `${(n / 1024 ** 3).toFixed(1)} GB`;
}

export function formatAge(seconds: number | null): string {
  if (seconds === null) return "none";
  if (seconds < 90) return `${Math.round(seconds)} s`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min`;
  return `${(seconds / 3600).toFixed(1)} h`;
}

export function AegisPlatformSection() {
  const { can } = useSession();
  const q = useQuery({
    queryKey: ["platform", "database"],
    queryFn: () => api<AegisDatabase>("/api/v1/platform/database"),
    refetchInterval: 30_000,
    enabled: can.admin,
  });
  if (!can.admin) return null;
  return (
    <section className="db-section" aria-label="Aegis platform">
      <h3>Aegis platform</h3>
      {q.isError ? <Failed what="Aegis's database health" error={q.error} /> : q.data ? <AegisDatabaseCard d={q.data} /> : <div className="muted">Checking Aegis's database...</div>}
    </section>
  );
}

export function AegisDatabaseCard({ d }: { d: AegisDatabase }) {
  const st = STATUS[d.status];
  const flag = d.status === "down" ? " panel--flag-bad" : d.status === "warn" ? " panel--flag-warn" : "";
  const rows: [string, string][] = [];
  if (d.round_trip_ms !== null) rows.push(["Answers in", `${Math.round(d.round_trip_ms)} ms`]);
  if (d.version) rows.push(["Version", d.version]);
  if (d.size_bytes !== null) rows.push(["Size", formatBytes(d.size_bytes)]);
  if (d.connections_used !== null && d.connections_max !== null) rows.push(["Connections", `${d.connections_used} of ${d.connections_max} in use`]);
  if (d.status !== "down") {
    rows.push(["Longest running query", formatAge(d.longest_query_seconds)]);
    rows.push(["Longest open transaction", formatAge(d.longest_transaction_seconds)]);
    rows.push(["Oldest idle in a transaction", formatAge(d.oldest_idle_in_transaction_seconds)]);
  }
  if (d.replicas !== null) rows.push(["Replicas", String(d.replicas)]);
  if (d.schema_current) rows.push(["Layout version", d.schema_current === d.schema_head ? `${d.schema_current} (current)` : `${d.schema_current} (expected ${d.schema_head ?? "unknown"})`]);
  return (
    <div className="db-grid">
      <div className={`panel db-card${flag}`} data-status={d.status}>
        <div className="row db-card__head">
          <b>Aegis database</b>
          <Chip tone={st.tone} className="db-card__status">
            {st.label}
          </Chip>
        </div>
        <div>{st.plain}</div>
        {d.status !== "ok" && (
          <ul className="db-small">
            {d.reasons.map((r) => (
              <li key={r}>{r}</li>
            ))}
          </ul>
        )}
        <dl className="db-small" style={{ display: "grid", gridTemplateColumns: "auto 1fr", gap: "2px 12px", margin: 0 }}>
          {rows.map(([k, v]) => (
            <div key={k} style={{ display: "contents" }}>
              <dt className="muted">{k}</dt>
              <dd style={{ margin: 0 }}>{v}</dd>
            </div>
          ))}
        </dl>
        <div className="db-small muted">Checked {rel(d.checked_at)}</div>
      </div>
    </div>
  );
}
