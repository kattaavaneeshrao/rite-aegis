/* Settings: one place for what an Admin sets up. Sections: Models, Notifications, Apps (with the Add an app checklist),
   People & roles and Integrations. The pages that lived on their own (AI models, People) are sections here, and their old
   routes redirect to them. */

import { Link, Navigate, useNavigate, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { fetchReadiness, readinessKey } from "../api/settings";
import { useScope } from "../console";
import { useSession } from "../session";
import { AddApp, StepRow } from "../settings/AddApp";
import { AccuracySection } from "../settings/Accuracy";
import { AppSettingsSection } from "../settings/AppSettingsSection";
import { EmailNotifications } from "../settings/EmailNotifications";
import { Chip, Empty, Failed, Loading, stamp } from "../ui/kit";
import { ModelsTab } from "./Agents";
import { People } from "./People";

export const SECTIONS = [
  ["models", "Models"],
  ["notifications", "Notifications"],
  ["apps", "Apps"],
  ["people", "People & roles"],
  ["integrations", "Integrations"],
  ["accuracy", "Accuracy"],
] as const;

type Section = (typeof SECTIONS)[number][0] | "add-app";

const isSection = (s: string | undefined): s is Section => s === "add-app" || SECTIONS.some(([id]) => id === s);

export function Settings() {
  const navigate = useNavigate();
  const raw = useParams().section;
  const { can } = useSession();
  if (!raw) return <Navigate to="/settings/models" replace />;
  if (!isSection(raw)) return <Navigate to="/settings/models" replace />;
  const on = raw === "add-app" ? "apps" : raw;
  return (
    <>
      <div className="eyebrow">Settings</div>
      <div className="tabs" role="tablist" aria-label="Settings sections">
        {SECTIONS.map(([id, label]) => (
          <button key={id} role="tab" aria-selected={on === id} className={`tab ${on === id ? "is-on" : ""}`} onClick={() => navigate(`/settings/${id}`)}>
            {label}
          </button>
        ))}
      </div>
      {!can.admin && raw !== "models" ? (
        <Empty title="Settings are for Admins.">Ask an Admin to change these.</Empty>
      ) : raw === "models" ? (
        <>
          <p className="lede">
            The AI model each agent uses. Set the models up here; choose one for an agent on the <Link to="/agents">Agents</Link> page.
          </p>
          <ModelsTab />
        </>
      ) : raw === "notifications" ? (
        <Notifications />
      ) : raw === "apps" ? (
        <AppSettingsSection />
      ) : raw === "add-app" ? (
        <AddApp />
      ) : raw === "people" ? (
        <People />
      ) : raw === "accuracy" ? (
        <AccuracySection />
      ) : (
        <Integrations />
      )}
    </>
  );
}

interface Delivery {
  id: string;
  incident_id: string;
  product: string;
  environment: string;
  kind: string;
  channel: string;
  status: string;
  attempts: number;
  last_error: string | null;
  created_at: string;
}

const deliveriesKey = ["notifications", "deliveries"] as const;

/** Who is told: the channel boxes on the environment's System Map, and what was sent lately. */
function Notifications() {
  const { product, env } = useScope();
  const ready = useQuery({
    queryKey: readinessKey(product?.key ?? "", env?.key ?? ""),
    queryFn: () => fetchReadiness(product?.key ?? "", env?.key ?? ""),
    enabled: !!product && !!env,
  });
  const sent = useQuery({ queryKey: deliveriesKey, queryFn: () => api<Delivery[]>("/api/v1/notifications/deliveries?limit=30") });
  const step = ready.data?.steps.find((s) => s.key === "notifications");
  return (
    <>
      <div className="page-head">
        <h1>Notifications</h1>
      </div>
      <p className="lede">
        Aegis tells people about incidents and approvals through the Microsoft Teams and Email boxes on each environment's System
        Map. Add or change a channel on the map; this page shows whether one is set for {product && env ? `${product.name} ${env.key}` : "an environment"} and what was sent.
      </p>
      {ready.isError ? (
        <Failed what="the notification channel" error={ready.error} />
      ) : step && product && env ? (
        <ol className="stack" style={{ listStyle: "none", margin: 0, padding: 0 }}>
          <StepRow product={product.key} env={env.key} s={step} onTested={() => void ready.refetch()} />
        </ol>
      ) : (
        <Loading what="the channel" />
      )}
      <EmailNotifications />
      <section className="panel" style={{ marginTop: 16 }}>
        <div className="panel__head">
          <h2>Recently sent</h2>
          <span className="panel__meta">{sent.data ? `${sent.data.length} latest` : ""}</span>
        </div>
        {sent.isError ? (
          <Failed what="what was sent" error={sent.error} />
        ) : !sent.data ? (
          <Loading what="deliveries" />
        ) : sent.data.length === 0 ? (
          <p className="hint">Nothing sent yet.</p>
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">When</th>
                  <th scope="col">Where</th>
                  <th scope="col">Channel</th>
                  <th scope="col">What</th>
                  <th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {sent.data.map((d) => (
                  <tr key={d.id}>
                    <td className="small">{stamp(d.created_at)}</td>
                    <td className="mono small">
                      {d.product}/{d.environment}
                    </td>
                    <td>{d.channel === "teams" ? "Teams" : "Email"}</td>
                    <td className="small">{d.kind.replace(/_/g, " ")}</td>
                    <td>
                      <Chip tone={d.status === "sent" ? "ok" : d.status === "failed" ? "bad" : "neutral"}>{d.status}</Chip>
                      {d.last_error && <div className="hint">{d.last_error}</div>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}

/** The existing integration pages, in one place. */
function Integrations() {
  const links: [string, string, string][] = [
    ["/map", "System Map", "Loki, probes, databases, the Action endpoint and Teams or Email for an environment."],
    ["/catalog/log-mapping", "Log mapping", "How an application's log lines are read."],
    ["/catalog/freshness", "Freshness", "The tables Aegis loads on a schedule."],
    ["/catalog/knowledge", "Knowledge", "The documents the agents search."],
    ["/apps", "Applications & Environments", "Register an application and add its environments."],
    ["/settings/add-app", "Add an app", "The checklist of what an application still needs, with a test for each step."],
  ];
  return (
    <>
      <div className="page-head">
        <h1>Integrations</h1>
      </div>
      <p className="lede">Where Aegis connects to the systems around it. Each opens its own page.</p>
      <div className="stack">
        {links.map(([to, label, text]) => (
          <section className="panel" key={to}>
            <div className="row" style={{ justifyContent: "space-between" }}>
              <div>
                <b>{label}</b>
                <div className="small">{text}</div>
              </div>
              <Link className="btn btn--sm" to={to}>
                Open
              </Link>
            </div>
          </section>
        ))}
      </div>
    </>
  );
}
