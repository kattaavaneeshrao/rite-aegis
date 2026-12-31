/* The open-incidents ticker under the top bar: this application's open incidents, this environment's first. */

import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useIncidents } from "../api/queries";
import { useScope } from "../console";
import { incidentTitle } from "../incidents/wording";
import { Chip, Icon, Prio } from "../ui/kit";

const ORDER = ["CRITICAL", "HIGH", "MEDIUM", "LOW"];

export function Ticker() {
  const { product, env } = useScope();
  const navigate = useNavigate();
  const [paused, setPaused] = useState(false);
  const open = useIncidents({ product: product?.key, scope: "all", state: "open" });
  const items = [...(open.data ?? [])].sort(
    (a, b) =>
      (a.environment === env?.key ? -1 : 0) - (b.environment === env?.key ? -1 : 0) || ORDER.indexOf(a.priority) - ORDER.indexOf(b.priority),
  );
  const one = (copy: string) =>
    items.map((i) => (
      <button key={`${copy}${i.id}`} className={`tk-item ${i.environment !== env?.key ? "tk-other" : ""}`} onClick={() => navigate(`/incident/${i.id}`)}>
        <Prio p={i.priority} />
        <span className="tk-env">{i.environment}</span>
        <span className="tk-title">{incidentTitle(i)}</span>
      </button>
    ));
  return (
    <div className={`ticker ${paused ? "paused" : ""}`} role="region" aria-label="Open incidents">
      <span className={`dot dot--bad ${items.length ? "dot--live" : ""}`} />
      <span className="eyebrow">Open</span>
      <Chip className="chip--mono">{open.isError ? "?" : items.length}</Chip>
      <div className="tk-viewport">
        {open.isError ? (
          <span className="muted small">Open incidents couldn't be loaded.</span>
        ) : items.length ? (
          <div className={`tk-track ${items.length > 3 ? "run" : ""}`}>
            {one("a")}
            {items.length > 3 && one("b")}
          </div>
        ) : (
          <span className="muted small">{open.isLoading ? "Loading…" : "No open incidents in any environment."}</span>
        )}
      </div>
      <button className="btn btn--ghost btn--sm" onClick={() => setPaused(!paused)} aria-label={paused ? "Play" : "Pause"}>
        <Icon name={paused ? "play" : "pause"} />
      </button>
    </div>
  );
}
