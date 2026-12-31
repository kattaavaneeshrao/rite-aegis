/* The map's SVG (the prototype's nodeSvg, linkSvg and its editing gestures): drag a node to move it, drag from its
   green handle to another node to connect them (the box under the pointer lights up before you let go), or click the
   handle and then a box. Each connection is an arrow from the box it starts at to the box it ends at. Drop a palette
   item to add one. */

import { useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from "react";
import type { Component, ComponentType, Link } from "../api/maps";

export type Shown = "ok" | "warn" | "bad" | "unknown";
export const MAP_STATE: Record<Shown, [string, string]> = {
  ok: ["Connected", "#3DED97"],
  warn: ["Degraded", "#d9a441"],
  bad: ["Down", "#ff7a52"],
  unknown: ["Not monitored", "#6b7280"],
};
export const shownOf = (s: string | undefined): Shown =>
  s === "connected" ? "ok" : s === "degraded" ? "warn" : s === "down" ? "bad" : "unknown";

const GLYPH: Record<string, string> = {
  aegis: "◆", loki: "≡", kb: "▤", actions: "⚡", teams: "✉", email: "✉", grafana: "▦", ticketing: "☐",
  frontend: "▢", backend: "▥", app: "▣", database: "◫", bus: "⇄", sftp: "▭", saas: "☁",
};
const ARROW_COLOURS = [...new Set([...Object.values(MAP_STATE).map(([, c]) => c), "#9a9aa0"])];
const arrowId = (c: string) => `arrow-${c.replace(/[^a-z0-9]/gi, "")}`;
const RANK: Record<Shown, number> = { ok: 0, unknown: 0, warn: 1, bad: 2 };

interface Props {
  components: Component[];
  links: Link[];
  types: Record<string, ComponentType>;
  status: Record<string, Shown>;
  edit: boolean;
  selected: string | null;
  selectedLink: string | null;
  /** Components the editor should mark yellow: something to fill in or test. */
  attention?: Set<string>;
  onSelect: (id: string | null) => void;
  onSelectLink?: (id: string) => void;
  onMove?: (id: string, x: number, y: number) => void;
  onConnect?: (a: string, b: string) => void;
  onDrop?: (type: string, x: number, y: number) => void;
  emptyText?: string;
}

export function Canvas(p: Props) {
  const svg = useRef<SVGSVGElement>(null);
  const [drag, setDrag] = useState<{ kind: "move" | "link"; id: string; sx: number; sy: number; x: number; y: number } | null>(null);
  // Click-to-connect: the box whose handle was clicked, waiting for the box to connect to, and where the pointer is.
  const [pending, setPending] = useState<{ id: string; x: number; y: number } | null>(null);
  // The box under the pointer while connecting.
  const [target, setTarget] = useState<string | null>(null);
  const connecting = drag?.kind === "link" ? drag.id : pending?.id ?? null;

  const point = (e: { clientX: number; clientY: number }) => {
    const el = svg.current;
    if (!el) return { x: 0, y: 0 };
    const pt = el.createSVGPoint();
    pt.x = e.clientX;
    pt.y = e.clientY;
    const m = el.getScreenCTM();
    const r = m ? pt.matrixTransform(m.inverse()) : pt;
    return { x: r.x, y: r.y };
  };
  const at = (id: string) => p.components.find((c) => c.id === id);
  const near =
    !p.edit && p.selected
      ? new Set([p.selected, ...p.links.filter((l) => l.a === p.selected || l.b === p.selected).flatMap((l) => [l.a, l.b])])
      : null;

  // Connecting a box to itself or to one it is already joined to (either way round) does nothing.
  const joined = (a: string, b: string) => p.links.some((l) => (l.a === a && l.b === b) || (l.a === b && l.b === a));
  const nodeAt = (e: { clientX: number; clientY: number }) =>
    (document.elementFromPoint(e.clientX, e.clientY) as Element | null)?.closest("[data-node]")?.getAttribute("data-node") ?? null;
  const stopConnecting = () => {
    setPending(null);
    setTarget(null);
  };
  useEffect(() => {
    if (!pending) return;
    const key = (e: KeyboardEvent) => e.key === "Escape" && stopConnecting();
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, [pending]);
  // Leaving edit mode drops a half-made connection.
  useEffect(() => {
    if (!p.edit) stopConnecting();
  }, [p.edit]);

  const down = (e: ReactPointerEvent, id: string, kind: "move" | "link") => {
    if (!p.edit) return;
    e.preventDefault();
    e.stopPropagation();
    if (pending && kind === "move") {
      // Second click of click-to-connect: this box is where the connection ends.
      if (id !== pending.id && !joined(pending.id, id)) p.onConnect?.(pending.id, id);
      stopConnecting();
      return;
    }
    setPending(null);
    const q = point(e);
    (e.target as Element).setPointerCapture?.(e.pointerId);
    setDrag({ kind, id, sx: q.x, sy: q.y, x: q.x, y: q.y });
  };
  const move = (e: ReactPointerEvent) => {
    if (pending) {
      const q = point(e);
      setPending({ ...pending, x: q.x, y: q.y });
      setTarget(nodeAt(e));
      return;
    }
    if (!drag) return;
    const q = point(e);
    setDrag({ ...drag, x: q.x, y: q.y });
    if (drag.kind === "link") setTarget(nodeAt(e));
  };
  const up = (e: ReactPointerEvent) => {
    if (!drag) return;
    const d = drag;
    setDrag(null);
    setTarget(null);
    if (d.kind === "link") {
      if (Math.abs(d.x - d.sx) + Math.abs(d.y - d.sy) <= 4) {
        // A click on the handle, not a drag: now click the box to connect to (Esc cancels).
        setPending({ id: d.id, x: d.x, y: d.y });
        return;
      }
      const to = nodeAt(e);
      if (to && to !== d.id && !joined(d.id, to)) p.onConnect?.(d.id, to);
      return;
    }
    const c = at(d.id);
    if (!c) return;
    const dx = d.x - d.sx;
    const dy = d.y - d.sy;
    if (Math.abs(dx) + Math.abs(dy) > 3) p.onMove?.(d.id, clamp(c.x + dx, 40, 1240), clamp(c.y + dy, 40, 650));
    else p.onSelect(d.id);
  };

  return (
    <svg
      ref={svg}
      className={`map ${p.edit ? "editing" : ""}`}
      viewBox="0 0 1280 690"
      role="img"
      aria-label="System map"
      onPointerMove={move}
      onPointerUp={up}
      onPointerDown={() => stopConnecting()}
      onDragOver={(e) => p.edit && e.preventDefault()}
      onDrop={(e) => {
        if (!p.edit) return;
        e.preventDefault();
        const type = e.dataTransfer.getData("text/plain");
        if (!p.types[type]) return;
        const q = point(e);
        p.onDrop?.(type, clamp(q.x, 40, 1240), clamp(q.y, 40, 630));
      }}
    >
      <defs>
        {ARROW_COLOURS.map((c) => (
          <marker key={c} id={arrowId(c)} viewBox="0 0 10 10" refX={9} refY={5} markerWidth={8} markerHeight={8} orient="auto">
            <path d="M0,0 L10,5 L0,10 z" fill={c} />
          </marker>
        ))}
      </defs>
      {p.links.map((l) => {
        const a = at(l.a);
        const b = at(l.b);
        if (!a || !b) return null;
        const sa = p.status[l.a] ?? "unknown";
        const sb = p.status[l.b] ?? "unknown";
        const s = RANK[sa] >= RANK[sb] ? sa : sb;
        const col = p.edit ? (p.selectedLink === l.id ? "#3DED97" : "rgba(255,255,255,.35)") : MAP_STATE[s === "unknown" ? "ok" : s][1];
        const dim = near && !(l.a === p.selected || l.b === p.selected);
        const [ax, ay, bx, by] = edge(a, b, p.types, drag);
        const tip = col.startsWith("#") ? col : "#9a9aa0";
        return (
          <g key={l.id} className={dim ? "dim" : ""} onClick={() => p.edit && p.onSelectLink?.(l.id)}>
            <line x1={ax} y1={ay} x2={bx} y2={by} stroke={col} strokeOpacity={p.edit ? 1 : 0.55} strokeWidth={2} strokeDasharray={s === "bad" && !p.edit ? "6 5" : undefined} markerEnd={`url(#${arrowId(tip)})`} />
            <circle cx={ax} cy={ay} r={3} fill={col} fillOpacity={p.edit ? 1 : 0.55} />
            {p.edit && <line x1={ax} y1={ay} x2={bx} y2={by} stroke="transparent" strokeWidth={14} style={{ cursor: "pointer" }} />}
            <title>
              {a.name} → {b.name}: {l.label}
            </title>
          </g>
        );
      })}
      {p.components.map((n) => {
        const t = p.types[n.type];
        const shape = t?.shape ?? "system";
        const st = p.status[n.id] ?? "unknown";
        const col = MAP_STATE[st][1];
        const sel = p.selected === n.id;
        const stroke = p.edit ? (sel ? "#3DED97" : p.attention?.has(n.id) ? "#d9a441" : "rgba(255,255,255,.4)") : col;
        const [x, y] = offset(n, drag);
        const size = shape === "hub" ? 30 : 25;
        // While connecting: the box under the pointer lights up (green: let go to connect; amber: can't), and the
        // other boxes that could take the connection get a faint dashed ring.
        const mode = !connecting || connecting === n.id ? null : joined(connecting, n.id) ? "no" : target === n.id ? "yes" : "can";
        const ring = mode === "yes" ? "#3DED97" : mode === "no" ? "#d9a441" : "rgba(61,237,151,.5)";
        const reach = (shape === "external" ? 26 : size) + 9;
        return (
          <g
            key={n.id}
            className={`node ${near && !near.has(n.id) ? "dim" : ""}`}
            data-node={n.id}
            onPointerDown={(e) => down(e, n.id, "move")}
            onClick={() => !p.edit && p.onSelect(n.id)}
          >
            {mode && (target === n.id || mode === "can") && (
              <g pointerEvents="none">
                {shape === "external" ? (
                  <circle cx={x} cy={y} r={reach} fill={mode === "yes" ? "rgba(61,237,151,.14)" : "none"} stroke={ring} strokeWidth={mode === "can" ? 1.5 : 3} strokeDasharray={mode === "can" ? "4 4" : undefined} />
                ) : (
                  <rect x={x - reach} y={y - reach} width={reach * 2} height={reach * 2} rx={16} fill={mode === "yes" ? "rgba(61,237,151,.14)" : "none"} stroke={ring} strokeWidth={mode === "can" ? 1.5 : 3} strokeDasharray={mode === "can" ? "4 4" : undefined} />
                )}
                {target === n.id && (
                  <text x={x} y={y - reach - 8} textAnchor="middle" fill={ring} fontSize={12} fontWeight={600}>
                    {mode === "yes" ? "Release to connect" : "Already connected"}
                  </text>
                )}
              </g>
            )}
            {shape === "external" ? (
              <circle cx={x} cy={y} r={26} fill="#0a0a0b" stroke={stroke} strokeWidth={sel ? 2.5 : 1.5} />
            ) : (
              <rect x={x - size} y={y - size} width={size * 2} height={size * 2} rx={10} fill={shape === "hub" ? "#131315" : "#0a0a0b"} stroke={stroke} strokeWidth={sel ? 2.5 : 1.5} />
            )}
            <text x={x} y={y + 6} textAnchor="middle" fill="rgba(255,255,255,.7)" fontSize={18}>
              {GLYPH[n.type] ?? "▢"}
            </text>
            {!p.edit && <circle cx={x + 22} cy={y - 22} r={6} fill={col} />}
            <text x={x} y={y + 48} textAnchor="middle" fill="#fff" fontSize={13} fontWeight={500}>
              {n.name}
            </text>
            {p.edit && (
              <circle
                className="handle"
                cx={x + (shape === "external" ? 30 : 36)}
                cy={y}
                r={7}
                fill="#06211A"
                stroke="#3DED97"
                strokeWidth={1.5}
                onPointerDown={(e) => down(e, n.id, "link")}
              >
                <title>Drag to another component to connect</title>
              </circle>
            )}
          </g>
        );
      })}
      {connecting && at(connecting) && (() => {
        const from = at(connecting)!;
        const tip = drag?.kind === "link" ? drag : pending!;
        const to = target && target !== connecting && !joined(connecting, target) ? at(target) : undefined;
        // Over a box it can join, the line snaps to that box's edge so the drop looks settled.
        const [x1, y1, x2, y2] = to ? edge(from, to, p.types, null) : [from.x, from.y, tip.x, tip.y];
        return (
          <g pointerEvents="none">
            <line x1={x1} y1={y1} x2={x2} y2={y2} stroke="#3DED97" strokeWidth={2} strokeDasharray={to ? undefined : "5 4"} markerEnd={`url(#${arrowId(MAP_STATE.ok[1])})`} />
            {pending && !to && (
              <text x={tip.x + 12} y={tip.y - 10} fill="#3DED97" fontSize={12}>
                Click a box to connect (Esc cancels)
              </text>
            )}
          </g>
        );
      })()}
      {p.emptyText && (
        <text x={640} y={430} textAnchor="middle" fill="rgba(255,255,255,.5)" fontSize={15}>
          {p.emptyText}
        </text>
      )}
    </svg>
  );
}

const clamp = (v: number, lo: number, hi: number) => Math.round(Math.min(hi, Math.max(lo, v)));

/** Half the box's size, as drawn. */
const reachOf = (c: Component, types: Record<string, ComponentType>) => {
  const shape = types[c.type]?.shape ?? "system";
  return shape === "external" ? 26 : shape === "hub" ? 30 : 25;
};

/** A link's two ends on the edges of its boxes (not their centres), so the arrowhead is seen. */
function edge(a: Component, b: Component, types: Record<string, ComponentType>, drag: Parameters<typeof offset>[1]): [number, number, number, number] {
  const [ax, ay] = offset(a, drag);
  const [bx, by] = offset(b, drag);
  const dx = bx - ax;
  const dy = by - ay;
  const len = Math.hypot(dx, dy) || 1;
  const cut = (c: Component, other: "a" | "b") => {
    const circle = (types[c.type]?.shape ?? "system") === "external";
    const half = reachOf(c, types);
    // A square's edge is further along the diagonals than a circle's.
    const t = circle ? half : half / Math.max(Math.abs(dx) / len, Math.abs(dy) / len);
    return (t + (other === "b" ? 4 : 2)) / len;
  };
  const ka = cut(a, "a");
  const kb = cut(b, "b");
  if (ka + kb >= 1) return [ax, ay, bx, by];
  return [ax + dx * ka, ay + dy * ka, bx - dx * kb, by - dy * kb];
}

function offset(c: Component, drag: { kind: string; id: string; sx: number; sy: number; x: number; y: number } | null): [number, number] {
  if (drag?.kind === "move" && drag.id === c.id) return [c.x + drag.x - drag.sx, c.y + drag.y - drag.sy];
  return [c.x, c.y];
}
