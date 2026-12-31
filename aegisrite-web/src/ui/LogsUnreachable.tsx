/* A log source Aegis cannot reach means nothing in that environment is being watched: said as a red banner, not a
   grey card. The state comes from GET /health/services (the signals service writes it every 15 s). */

import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, qs } from "../api/client";
import { Icon, stamp } from "./kit";

export interface ServiceRow {
  name: string;
  kind: "log_source" | "component";
  state: string;
  detail: string;
  last_seen_at: string | null;
}

export const servicesKey = (scope: { product: string; environment: string }) => ["health", "services", scope] as const;

/** The services of one environment, shared by the System Health page, its banner and the dashboard. */
export const useServices = (scope: { product: string; environment: string }) =>
  useQuery({ queryKey: servicesKey(scope), queryFn: () => api<ServiceRow[]>(`/api/v1/health/services${qs(scope)}`), refetchInterval: 30_000 });

/** The log source that cannot be reached (down: failed or stopped), if any. */
export const unreachableSource = (rows: ServiceRow[] | undefined) => rows?.find((r) => r.kind === "log_source" && r.state === "down");

export function LogsUnreachableBanner({ env, source }: { env: string; source: ServiceRow }) {
  return (
    <div className="banner banner--bad" role="alert" data-testid="logs-unreachable">
      <Icon name="alert" size={18} />
      <div className="banner__body">
        <b>{env} is not being monitored:</b> logs unreachable {source.last_seen_at ? `since ${stamp(source.last_seen_at)}` : "since Aegis started looking"} ({source.detail}).{" "}
        <Link to="/map?select=loki">Open the Loki settings on the System Map →</Link>
      </div>
    </div>
  );
}

/** The banner for one environment, or nothing while its log source is reachable. */
export function EnvLogsBanner({ product, env }: { product: string; env: string }) {
  const q = useServices({ product, environment: env });
  const source = unreachableSource(q.data);
  return source ? <LogsUnreachableBanner env={env} source={source} /> : null;
}
