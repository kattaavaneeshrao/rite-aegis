/* The prototype's building blocks (chip, prio, stamp, rel, dur...), as components with the same class names, so
   every page renders exactly the markup the prototype does. */

import { createElement, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { ICONS, type IconName } from "./icons";
import { prefs } from "./prefs";

/* An icon's markup (src/ui/icons.ts) read into its SVG shapes once, so React builds the elements itself and no
   HTML string is ever put into the page. Only these shape tags and plain attributes are taken; anything else in
   the markup is left out. */
type Shape = { tag: string; attrs: Record<string, string> };
const SHAPE = /<(path|circle|line|rect|ellipse|polygon|polyline)((?:\s+[a-z][a-z0-9]*="[^"<>]*")*)\s*\/>/g;
const ATTRIBUTE = /([a-z][a-z0-9]*)="([^"<>]*)"/g;
const GEOMETRY = new Set(["d", "cx", "cy", "r", "rx", "ry", "x", "y", "x1", "x2", "y1", "y2", "width", "height", "points"]);
const SHAPES = new Map<string, Shape[]>();

export function iconShapes(markup: string): Shape[] {
  const known = SHAPES.get(markup);
  if (known) return known;
  const shapes = [...markup.matchAll(SHAPE)].map(([, tag = "", attributes = ""]) => ({
    tag,
    attrs: Object.fromEntries(
      [...attributes.matchAll(ATTRIBUTE)].map(([, key = "", value = ""]): [string, string] => [key, value]).filter(([key]) => GEOMETRY.has(key)),
    ),
  }));
  SHAPES.set(markup, shapes);
  return shapes;
}

export function Icon({ name, size = 16 }: { name: IconName | string; size?: number }) {
  const paths = (ICONS as Record<string, string>)[name] ?? "";
  return (
    <svg
      xmlns="http://www.w3.org/2000/svg"
      width={size}
      height={size}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={2}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {iconShapes(paths).map(({ tag, attrs }, i) => createElement(tag, { key: i, ...attrs }))}
    </svg>
  );
}

export type Tone = "neutral" | "ok" | "warn" | "bad" | "info" | "ai" | "brand" | "critical";

/** Status never rides on colour alone: every toned chip carries an icon as well as its words. */
const TONE_ICON: Partial<Record<Tone, IconName>> = { ok: "check", warn: "alert", bad: "octagon", critical: "flag", info: "info", ai: "sparkles" };

export function Chip({ tone = "neutral", children, className = "", icon }: { tone?: Tone; children: ReactNode; className?: string; icon?: IconName | false }) {
  const name = icon === false ? undefined : (icon ?? TONE_ICON[tone]);
  return (
    <span className={`chip ${tone !== "neutral" ? `chip--${tone}` : ""} ${className}`.trim()}>
      {name && <Icon name={name} size={12} />}
      {children}
    </span>
  );
}

/* ------------------------------------------------------------------------------------------- vocabulary */
export const STATE: Record<string, string> = {
  OPEN: "Open", SUSPECTED: "Suspected", LOGGED_ONLY: "Logged only", HELD: "Held", AWAITING_APPROVAL: "Awaiting approval",
  EXECUTING: "Executing", HEALING: "Healing", AWAITING_DBA: "Awaiting DBA", RESYNC_WINDOW: "Re-sync window",
  INVESTIGATING: "Investigating", FAILED: "Failed", AWAITING_CODE_FIX: "Waiting for a code fix", VERIFYING: "Verifying", RESOLVED: "Resolved", CLOSED: "Closed",
};
export const OUTCOME: Record<string, string> = {
  pending: "Deciding", would_run: "Would run", would_request_approval: "Would ask approval", no_automatic_action: "No automatic action",
  held: "Held", awaiting_approval: "Awaiting approval", rejected: "Rejected", expired: "Approval expired",
  refused: "Refused at last check", precondition_failed: "Precondition failed", running: "Running", ran_verified: "Ran and verified",
  ran_failed: "Ran and failed", in_hand: "Being done by hand",
};
export const TIER: Record<string, string> = { auto: "Auto", approve: "Needs approval", human: "Human action", investigate: "Investigate" };
export const MODE: Record<string, string> = { shadow: "Observe", supervised: "Supervised", autonomous: "Autonomous" };

const STATE_TONE: Record<string, Tone> = {
  RESOLVED: "ok", CLOSED: "neutral", FAILED: "bad", HELD: "warn", AWAITING_APPROVAL: "warn", SUSPECTED: "warn", AWAITING_CODE_FIX: "warn",
  EXECUTING: "info", HEALING: "info", INVESTIGATING: "info", VERIFYING: "info",
};
const PRIO_TONE: Record<string, Tone> = { CRITICAL: "critical", HIGH: "bad", MEDIUM: "warn", LOW: "neutral" };
const TIER_TONE: Record<string, Tone> = { auto: "ok", approve: "warn", human: "bad", investigate: "info" };
const MODE_TONE: Record<string, Tone> = { autonomous: "ok", supervised: "warn", shadow: "neutral" };

export const isOpen = (status: string) => !["RESOLVED", "CLOSED"].includes(status);

export function Prio({ p, count }: { p: string; count?: number }) {
  return (
    <Chip tone={PRIO_TONE[p] ?? "neutral"}>
      {p.charAt(0) + p.slice(1).toLowerCase()}
      {count !== undefined && ` ${count}`}
    </Chip>
  );
}
export const StateChip = ({ s }: { s: string }) => <Chip tone={STATE_TONE[s] ?? "neutral"}>{STATE[s] ?? s}</Chip>;
export const TierChip = ({ t }: { t: string }) => <Chip tone={TIER_TONE[t] ?? "neutral"}>{TIER[t] ?? t}</Chip>;
export const ModeChip = ({ m }: { m: string }) => <Chip tone={MODE_TONE[m] ?? "neutral"}>{MODE[m] ?? m}</Chip>;

/* ------------------------------------------------------------------------------------------- time */
export const TZ: Record<string, string> = { UTC: "UTC", IST: "Asia/Kolkata", US_ET: "America/New_York", US_PT: "America/Los_Angeles" };

export function stamp(iso: string | null | undefined): string {
  if (!iso) return "";
  const { timeZone, timeStyle } = prefs();
  const f = new Intl.DateTimeFormat(timeStyle === "12h" ? "en-US" : "en-GB", {
    timeZone: TZ[timeZone], day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", second: "2-digit",
    hour12: timeStyle === "12h",
  });
  return `${f.format(new Date(iso))} ${timeZone === "UTC" ? "UTC" : timeZone.replace("US_", "")}`;
}

export function rel(iso: string): string {
  const s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (s < 10) return "just now";
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export const Since = ({ iso }: { iso: string }) => (
  <time className="mono small" title={stamp(iso)}>
    {rel(iso)}
  </time>
);

export function dur(sec: number | null | undefined): string {
  if (sec == null) return "n/a";
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  if (m < 60) return `${m}m ${String(sec % 60).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return h < 48 ? `${h}h ${String(m % 60).padStart(2, "0")}m` : `${Math.floor(h / 24)}d ${h % 24}h`;
}

/* ------------------------------------------------------------------------------------------- page parts */
/** Where a "nothing here" panel sends the reader next: an in-app route, or a button handler. */
export type EmptyAction = { label: string; to?: string; onClick?: () => void };

/** A "nothing here" panel: an icon, what is empty, one line of help, and (optionally) the next step as a link/button. */
export function EmptyState({ title, children, icon = "info", action, bare = false }: { title: string; children?: ReactNode; icon?: IconName | string; action?: EmptyAction | null; bare?: boolean }) {
  const body = (
    <div className="empty" role="status">
      <span className="empty__icon"><Icon name={icon} size={22} /></span>
      <b>{title}</b>
      {children && <span className="empty__help">{children}</span>}
      {action &&
        (action.to ? (
          <Link className="btn btn--sm empty__action" to={action.to}>
            {action.label}
          </Link>
        ) : (
          <button type="button" className="btn btn--sm empty__action" onClick={action.onClick}>
            {action.label}
          </button>
        ))}
    </div>
  );
  return bare ? body : <div className="panel">{body}</div>;
}

/** The older name; same component. */
export const Empty = EmptyState;

/** A grey shimmer block that stands in for data that is still loading. */
export function Skeleton({ lines = 3, className = "" }: { lines?: number; className?: string }) {
  return (
    <div className={`skeleton ${className}`.trim()} aria-hidden="true">
      {Array.from({ length: lines }, (_, i) => (
        <i key={i} style={{ width: `${100 - ((i * 17) % 40)}%` }} />
      ))}
    </div>
  );
}

/** A query's failure, said plainly where its data would be; never sample data in its place. */
export function Failed({ what, error }: { what: string; error: unknown }) {
  const message = error instanceof Error ? error.message : String(error);
  return (
    <div className="banner banner--bad" role="alert">
      <Icon name="octagon" size={18} />
      <div className="banner__body">
        <b>Couldn't load {what}.</b> {message}
      </div>
    </div>
  );
}

export const Loading = ({ what, lines = 3 }: { what: string; lines?: number }) => (
  <div className="loading" role="status" aria-busy="true">
    <p className="hint">Loading {what}…</p>
    <Skeleton lines={lines} />
  </div>
);
