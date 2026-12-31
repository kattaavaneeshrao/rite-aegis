/* System Health > Services & Probes: the System Map components Aegis probes (frontend, backend, ...), one card each. */

import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, qs } from "../api/client";
import { useHere } from "../console";
import { Chip, Empty, Failed, rel, type Tone } from "../ui/kit";

export interface ProbeCheck {
  id: string;
  name: string;
  kind: string;
  address: string;
  status: "up" | "down" | "not_checked";
  checked_at: string | null;
  response_ms: number | null;
  detail: string | null;
  failures: number;
  failures_before_incident: number;
  interval_seconds: number;
  incident_id: string | null;
}

const STATUS: Record<ProbeCheck["status"], { tone: Tone; label: string }> = {
  up: { tone: "ok", label: "Healthy" },
  down: { tone: "bad", label: "Down" },
  not_checked: { tone: "neutral", label: "Not checked yet" },
};

const kindLabel = (k: string) => {
  const t = k.replace(/_/g, " ");
  return t.charAt(0).toUpperCase() + t.slice(1);
};

/** The probed System Map components for the selected application and environment. */
export function ProbesSection() {
  const { product, env } = useHere();
  const scope = { product: product.key, environment: env.key };
  const q = useQuery({ queryKey: ["health", "probes", scope], queryFn: () => api<ProbeCheck[]>(`/api/v1/health/probes${qs(scope)}`), refetchInterval: 30_000 });
  if (q.isError) return <Failed what="probes" error={q.error} />;
  if (!q.data) return null;
  return (
    <section className="db-section" aria-label="Probes">
      <h3>Probes</h3>
      {q.data.length ? (
        <div className="db-grid">
          {q.data.map((p) => (
            <ProbeCard key={p.id} probe={p} />
          ))}
        </div>
      ) : (
        <Empty icon="radar" title="Not monitored: no component has a probe address" action={{ label: "Add a probe address on the System Map", to: "/map" }}>
          Give a component an address on the System Map and Aegis checks it on a schedule.
        </Empty>
      )}
    </section>
  );
}

export function ProbeCard({ probe: p }: { probe: ProbeCheck }) {
  const st = STATUS[p.status] ?? STATUS.not_checked;
  const flag = p.status === "down" ? " panel--flag-bad" : "";
  return (
    <div className={`panel db-card${flag}`} data-status={p.status}>
      <div className="row db-card__head">
        <b>{p.name}</b>
        <Chip>{kindLabel(p.kind)}</Chip>
        <Chip tone={st.tone} className="db-card__status">
          {st.label}
        </Chip>
      </div>
      <div className="db-small">{p.address}</div>
      {p.status === "up" && p.response_ms !== null && <div className="db-big">answered in {p.response_ms} ms</div>}
      {p.status === "down" && (
        <div>
          <div className="db-amber">
            <b>
              no answer {p.failures} of {p.failures_before_incident} times
            </b>
          </div>
          {p.detail && <div className="db-detail">{p.detail}</div>}
        </div>
      )}
      {p.incident_id && (
        <div className="db-small">
          <Link to={`/incident/${p.incident_id}`}>Open the incident →</Link>
        </div>
      )}
      <div className="db-small muted">{p.checked_at ? `Checked ${rel(p.checked_at)}` : "Not checked yet"}</div>
    </div>
  );
}
