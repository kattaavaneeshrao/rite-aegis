/* Shift Reports (the prototype's reports): the Assistant agent's handover per environment, every 8 hours or when
   someone asks; written from facts only, or saying why not. */

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { AGENT_NAMES } from "../agents";
import { api, post, qs } from "../api/client";
import { useHere } from "../console";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, stamp } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

interface ShiftReport {
  id: string;
  product: string;
  environment: string;
  period_start: string;
  period_end: string;
  status: "written" | "unavailable" | "paused";
  summary: string | null;
  action_items: string[];
  // Counts, and lists (the approvals waiting, the log patterns, the services not up).
  facts: Record<string, unknown>;
  model: string | null;
  reason: string | null;
  requested_by: string | null;
  created_at: string;
}

const FACTS: [string, string, "ok" | "warn" | "neutral"][] = [
  ["incidents_opened", "opened", "neutral"],
  ["incidents_resolved", "resolved", "ok"],
  ["approvals_waiting", "approvals waiting", "warn"],
  ["log_patterns", "new or rising patterns", "neutral"],
  ["services_not_up", "services not up", "warn"],
];

/** How many: a count as it is, a list by its length. */
function count(value: unknown): number {
  return typeof value === "number" ? value : Array.isArray(value) ? value.length : 0;
}

function markdown(r: ShiftReport): string {
  return [
    `## ${r.environment} · ${stamp(r.period_start)} to ${stamp(r.period_end)}`,
    "",
    r.summary ?? "",
    ...(r.action_items.length ? ["", "**For the next shift**", ...r.action_items.map((x, i) => `${i + 1}. ${x}`)] : []),
  ].join("\n");
}

export function Reports() {
  const { product, env } = useHere();
  const { can } = useSession();
  const { toast } = useOverlays();
  const [asked, setAsked] = useState(0);
  const list = useQuery({
    queryKey: ["reports", product.key],
    queryFn: () => api<ShiftReport[]>(`/api/v1/reports${qs({ product: product.key, limit: 30 })}`),
    // After someone asks, look every 5 seconds for a minute.
    refetchInterval: Date.now() - asked < 60_000 ? 5_000 : 60_000,
  });
  const generate = async () => {
    try {
      await post("/api/v1/reports:generate", { product: product.key, environment: env.key });
      setAsked(Date.now());
      toast(`Asked: the ${AGENT_NAMES.assistant} writes ${env.key}'s report for the last 8 hours. It appears here when written.`, "info");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };
  const copy = async (r: ShiftReport) => {
    try {
      await navigator.clipboard.writeText(markdown(r));
      toast("Copied as Markdown.", "ok");
    } catch {
      toast("The browser didn't allow copying.", "warn");
    }
  };
  return (
    <>
      <div className="page-head">
        <h1>Shift Reports</h1>
        <span className="spacer" />
        <button className="btn btn--primary" onClick={() => void generate()} disabled={!can.manage} title={can.manage ? undefined : "Admins and Operators ask for one"}>
          <Icon name="sparkles" /> Write one for {env.key} now
        </button>
      </div>
      <p className="lede">
        The {AGENT_NAMES.assistant}'s handover per environment, every 8 hours or when someone asks: what happened in the shift and what
        the next shift should do. Written from facts only.
      </p>
      {list.isError ? (
        <Failed what="shift reports" error={list.error} />
      ) : !list.data ? (
        <Loading what="shift reports" />
      ) : !list.data.length ? (
        <Empty title={`No shift reports for ${product.name} yet.`}>The first is written at the end of the shift once an environment has lines or incidents, or now with the button above.</Empty>
      ) : (
        <div className="stack">
          {list.data.map((r) => (
            <section key={r.id} className="panel">
              <div className="panel__head">
                <h2>
                  <span className="mono">{r.environment}</span> · {stamp(r.period_start)} to {stamp(r.period_end)}
                </h2>
                <Chip tone={r.status === "written" ? "ai" : "warn"}>{r.status === "written" ? "AI" : r.status === "paused" ? "Paused" : "Unavailable"}</Chip>
                <span className="panel__meta">
                  {r.requested_by ? `asked by ${r.requested_by}` : "on schedule"} · {r.model ?? "no model"}
                </span>
                <span className="spacer" />
                {r.status === "written" && (
                  <button className="btn btn--sm" onClick={() => void copy(r)}>
                    <Icon name="copy" /> Copy as Markdown
                  </button>
                )}
              </div>
              {r.status === "written" ? (
                <>
                  <p>{r.summary}</p>
                  {r.action_items.length ? (
                    <>
                      <h3>For the next shift</h3>
                      <ol className="ord">
                        {r.action_items.map((x) => (
                          <li key={x}>
                            <span>{x}</span>
                          </li>
                        ))}
                      </ol>
                    </>
                  ) : (
                    <p className="hint">Nothing for the next shift to do.</p>
                  )}
                </>
              ) : (
                <div className="banner banner--warn">
                  <Icon name="alert" size={18} />
                  <div className="banner__body">
                    Not written: {r.reason ?? r.status}. Nothing is made up in its place; the facts below are what it would have been written from.
                  </div>
                </div>
              )}
              <details className="small">
                <summary className="hint">What it was written from</summary>
                <div className="row" style={{ marginTop: 6 }}>
                  {FACTS.map(([k, label, tone]) => (
                    <Chip key={k} tone={tone === "warn" && !count(r.facts[k]) ? "neutral" : tone}>
                      {count(r.facts[k])} {label}
                    </Chip>
                  ))}
                </div>
              </details>
            </section>
          ))}
        </div>
      )}
    </>
  );
}
