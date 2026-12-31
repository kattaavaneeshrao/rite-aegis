/* How often an incident was seen: "seen 14× · last 2 min ago" with a tiny per-hour sparkline, and the storm row's
   member components. The service sends the count per hour over the last 24 hours, oldest first. */

import type { IncidentListItem } from "../api/types";
import { rel } from "../ui/kit";

/** "seen 14× · last 2m ago"; "seen once · 47m ago" for a single detection. */
export function seenText(i: Pick<IncidentListItem, "occurrences" | "detection_count" | "last_seen_at">): string {
  const n = i.occurrences ?? i.detection_count ?? 1;
  return n > 1 ? `seen ${n}× · last ${rel(i.last_seen_at)}` : `seen once · ${rel(i.last_seen_at)}`;
}

/** SVG bars, one per hour, scaled to the busiest hour; empty hours show as a thin baseline tick. */
export function Sparkline({ series, width = 72, height = 18 }: { series?: number[]; width?: number; height?: number }) {
  if (!series?.length || !series.some((v) => v > 0)) return null;
  const max = Math.max(...series);
  const bar = width / series.length;
  return (
    <svg className="spark" width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={`${series.reduce((a, b) => a + b, 0)} detections in the last 24 hours`}>
      {series.map((v, k) => {
        const h = v ? Math.max(2, (v / max) * height) : 1;
        return <rect key={k} x={k * bar + 0.5} y={height - h} width={Math.max(bar - 1, 1)} height={h} rx={0.5} fill="currentColor" opacity={v ? 0.9 : 0.25} />;
      })}
    </svg>
  );
}

export function Seen({ i }: { i: IncidentListItem }) {
  return (
    <span className="seen row" style={{ gap: 8, marginTop: 4 }}>
      <span className="small mono">{seenText(i)}</span>
      <Sparkline series={i.occurrence_series} />
    </span>
  );
}
