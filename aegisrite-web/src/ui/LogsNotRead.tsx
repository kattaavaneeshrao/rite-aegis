/* A Loki on the saved map is not enough: until the application has a log mapping, the signals service skips its logs,
   so the Log Stream stays empty with no reason given. This says so where people look (System Health, the System Map)
   and sends an Admin straight to Catalog, Log mapping with a suggestion from that environment's Loki already running. */

import { Link } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchLogMapping } from "../api/catalog";
import { fetchMap } from "../api/maps";
import { useSession } from "../session";
import { EmptyState, Icon } from "./kit";

/** Where the Admin sets up log reading, with the suggestion for `env` started on arrival. */
export const setUpLogReadingTo = (env: string) => `/catalog/log-mapping?suggest=${encodeURIComponent(env)}`;

/** True when the environment's saved map has a log source but the application has no log mapping, so no line is read.
    False while either is loading or failed: this only speaks when it is sure. */
export function useLogsNotRead(product: string, env: string): boolean {
  const map = useQuery({ queryKey: ["maps", product, env], queryFn: () => fetchMap(product, env) });
  const hasSource = (map.data?.readiness ?? []).some((r) => r.need === "log" && r.given_by.length > 0);
  const mapping = useQuery({ queryKey: ["log-mapping", product], queryFn: () => fetchLogMapping(product), enabled: hasSource });
  return hasSource && !!mapping.data && !mapping.data.body;
}

const WHY = "Aegis needs to know which part of each line is the level and which is the service. It can suggest this from recent lines; you check it and save.";

function Action({ env }: { env: string }) {
  const { can } = useSession();
  return can.admin ? <Link to={setUpLogReadingTo(env)}>Set up log reading →</Link> : <span>An Admin sets it up under Catalog, Log mapping.</span>;
}

/** The banner for System Health and the System Map, or nothing while the logs are read (or there are none to read). */
export function LogsNotReadBanner({ product, productName, env }: { product: string; productName: string; env: string }) {
  if (!useLogsNotRead(product, env)) return null;
  return (
    <div className="banner banner--warn" role="status" data-testid="logs-not-read" style={{ marginBottom: 12 }}>
      <Icon name="alert" size={18} />
      <div className="banner__body">
        <b>Loki is connected, but Aegis isn't reading {productName}'s logs yet.</b> {WHY} <Action env={env} />
      </div>
    </div>
  );
}

/** What the log tabs show instead of an empty stream while the logs aren't read. */
export function LogsNotReadEmpty({ productName, env }: { productName: string; env: string }) {
  const { can } = useSession();
  return (
    <EmptyState
      icon="clip"
      title={`Aegis isn't reading ${productName}'s logs yet.`}
      action={can.admin ? { label: "Set up log reading", to: setUpLogReadingTo(env) } : null}
    >
      Loki is connected, so only one step is left. {WHY}
      {!can.admin && " An Admin sets it up under Catalog, Log mapping."}
    </EmptyState>
  );
}
