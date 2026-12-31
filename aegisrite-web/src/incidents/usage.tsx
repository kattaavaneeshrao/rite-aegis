/* Cost and usage: what the model calls made for one incident came to, per agent (the Aegis agents and the SDLC ones),
   and, on the AI models page, each app's model calls this month. Tokens only: the model registry holds no prices yet,
   so no cost is shown unless the service sends one. */

import { useQuery } from "@tanstack/react-query";
import { agentName } from "../agents";
import { api } from "../api/client";
import { Icon, Loading } from "../ui/kit";

export interface AgentUsage {
  agent_key: string;
  agent_name: string;
  calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  total_ms: number;
  models: string[];
  estimated_cost_usd: number | null;
}
export interface IncidentUsage {
  incident_id: string;
  calls: number;
  input_tokens: number | null;
  output_tokens: number | null;
  total_ms: number;
  estimated_cost_usd: number | null;
  agents: AgentUsage[];
}
export interface MonthlyUsage {
  month: string;
  apps: { product: string; calls: number; input_tokens: number | null; output_tokens: number | null }[];
}

const NUMBER = new Intl.NumberFormat("en-US");
/** A token count; "n/a" where the model's server did not report one. */
export const tokens = (n: number | null | undefined) => (n == null ? "n/a" : NUMBER.format(n));
export const cost = (usd: number | null | undefined) => (usd == null ? "n/a" : `$${usd < 0.01 && usd > 0 ? usd.toFixed(4) : usd.toFixed(2)}`);
/** Time spent in model calls, as milliseconds, seconds or minutes. */
export function spent(ms: number): string {
  if (ms < 1000) return `${ms} ms`;
  const s = ms / 1000;
  return s < 60 ? `${s.toFixed(1)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`;
}

export const fetchIncidentUsage = (id: string) => api<IncidentUsage>(`/api/v1/incidents/${id}/usage`);

/** The Usage card of the incident page; nothing is drawn while there are no calls (or the service has no usage to give). */
export function UsageCard({ incidentId }: { incidentId: string }) {
  const q = useQuery({ queryKey: ["incident", incidentId, "usage"], queryFn: () => fetchIncidentUsage(incidentId), refetchInterval: 60_000, retry: false });
  const u = q.data;
  if (!u || !u.calls) return null;
  const priced = u.estimated_cost_usd != null;
  return (
    <section className="panel" aria-label="Usage">
      <div className="panel__head">
        <h2>
          <Icon name="bot" /> Usage
        </h2>
        <span className="panel__meta">
          {u.calls} model call{u.calls === 1 ? "" : "s"} · {tokens(u.input_tokens)} in / {tokens(u.output_tokens)} out · {spent(u.total_ms)}
          {priced ? ` · about ${cost(u.estimated_cost_usd)}` : ""}
        </span>
      </div>
      <table className="tbl">
        <thead>
          <tr>
            <th>Agent</th>
            <th>Calls</th>
            <th>Tokens in</th>
            <th>Tokens out</th>
            <th>Time</th>
            <th>Model</th>
            {priced && <th>Cost</th>}
          </tr>
        </thead>
        <tbody>
          {u.agents.map((a) => (
            <tr key={a.agent_key}>
              <td>{agentName(a.agent_key) === a.agent_key ? a.agent_name : agentName(a.agent_key)}</td>
              <td>{a.calls}</td>
              <td>{tokens(a.input_tokens)}</td>
              <td>{tokens(a.output_tokens)}</td>
              <td>{spent(a.total_ms)}</td>
              <td className="mono">{a.models.join(", ") || "n/a"}</td>
              {priced && <td>{cost(a.estimated_cost_usd)}</td>}
            </tr>
          ))}
        </tbody>
      </table>
      {!priced && <p className="hint">Tokens only: no prices are set for these models, so there is no cost estimate.</p>}
    </section>
  );
}

/** Each app's model calls and tokens this month, for the AI models page. */
export function MonthlyUsageCard() {
  const q = useQuery({ queryKey: ["ai-models", "usage", "monthly"], queryFn: () => api<MonthlyUsage>("/api/v1/ai-models/usage/monthly"), staleTime: 60_000, retry: false });
  if (q.isError) return null;
  if (!q.data) return <Loading what="this month's usage" />;
  return (
    <section className="panel" aria-label="Model usage this month">
      <div className="panel__head">
        <h2>
          <Icon name="bot" /> Usage this month
        </h2>
        <span className="panel__meta">{q.data.month} (UTC)</span>
      </div>
      {!q.data.apps.length ? (
        <p className="hint">No model calls for an app yet this month.</p>
      ) : (
        <table className="tbl">
          <thead>
            <tr>
              <th>App</th>
              <th>Calls</th>
              <th>Tokens in</th>
              <th>Tokens out</th>
            </tr>
          </thead>
          <tbody>
            {q.data.apps.map((a) => (
              <tr key={a.product}>
                <td>{a.product}</td>
                <td>{a.calls}</td>
                <td>{tokens(a.input_tokens)}</td>
                <td>{tokens(a.output_tokens)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
