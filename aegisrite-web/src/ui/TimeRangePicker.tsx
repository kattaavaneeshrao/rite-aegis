/* A time range picker like Grafana's: quick ranges ("Last 24 hours") on the right, an absolute From/To with a calendar
   on the left. A range is kept as two expressions, so "now-24h" to "now" means the last 24 hours whenever it runs:
     now · now-15m · now-6h · now-2d · now-1w · 2026-11-20 09:30 · 2026-11-20 09:30:15 · 2026-11-20
   Absolute times are read in the console's display time zone (Display settings), the same one the lines are shown in. */

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { Icon, TZ } from "./kit";
import { usePrefs } from "./prefs";

export interface RangeExpr {
  from: string;
  to: string;
}

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const UNIT_MS: Record<string, number> = { s: 1000, m: MINUTE, h: HOUR, d: 24 * HOUR, w: 7 * 24 * HOUR };

/** Grafana's quick ranges, up to what Aegis keeps (4 days by default); longer ones are hidden by `keptHours`. */
export const QUICK_RANGES: { label: string; from: string; ms: number }[] = [
  { label: "Last 5 minutes", from: "now-5m", ms: 5 * MINUTE },
  { label: "Last 15 minutes", from: "now-15m", ms: 15 * MINUTE },
  { label: "Last 30 minutes", from: "now-30m", ms: 30 * MINUTE },
  { label: "Last 1 hour", from: "now-1h", ms: HOUR },
  { label: "Last 3 hours", from: "now-3h", ms: 3 * HOUR },
  { label: "Last 6 hours", from: "now-6h", ms: 6 * HOUR },
  { label: "Last 12 hours", from: "now-12h", ms: 12 * HOUR },
  { label: "Last 24 hours", from: "now-24h", ms: 24 * HOUR },
  { label: "Last 2 days", from: "now-2d", ms: 48 * HOUR },
  { label: "Last 4 days", from: "now-4d", ms: 96 * HOUR },
];

/** The IANA zone the console shows times in. */
export const zoneOf = (timeZone: string): string => TZ[timeZone] ?? "UTC";

function partsIn(at: Date, zone: string): Record<string, number> {
  const f = new Intl.DateTimeFormat("en-US", {
    timeZone: zone,
    hourCycle: "h23",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
  return Object.fromEntries(f.formatToParts(at).filter((p) => p.type !== "literal").map((p) => [p.type, Number(p.value)]));
}

/** How far `zone` is ahead of UTC at that moment, in ms. */
function offsetMs(at: number, zone: string): number {
  const p = partsIn(new Date(at), zone);
  return Date.UTC(p.year!, p.month! - 1, p.day!, p.hour!, p.minute!, p.second!) - Math.floor(at / 1000) * 1000;
}

/** A wall-clock time in `zone` as an instant; null when there is no such time (31 Feb, 25:00). */
export function zonedTime(y: number, mo: number, d: number, h: number, mi: number, s: number, zone: string): Date | null {
  const wall = Date.UTC(y, mo - 1, d, h, mi, s);
  let at = wall - offsetMs(wall, zone);
  at = wall - offsetMs(at, zone);
  const p = partsIn(new Date(at), zone);
  if (p.year !== y || p.month !== mo || p.day !== d || p.hour !== h || p.minute !== mi) return null;
  return new Date(at);
}

const pad = (n: number | undefined) => String(n ?? 0).padStart(2, "0");

/** "2026-11-20 09:30:15", the moment as a wall-clock time in `zone`. */
export function formatIn(at: Date, zone: string): string {
  const p = partsIn(at, zone);
  return `${p.year}-${pad(p.month)}-${pad(p.day)} ${pad(p.hour)}:${pad(p.minute)}:${pad(p.second)}`;
}

/** The moment an expression names, or null when it names none. */
export function parseTime(text: string, now: Date, zone: string): Date | null {
  const t = text.trim();
  const rel = /^now(?:\s*-\s*(\d+)\s*([smhdw]))?$/i.exec(t);
  if (rel) return new Date(now.getTime() - (rel[1] ? Number(rel[1]) * UNIT_MS[rel[2]!.toLowerCase()]! : 0));
  const abs = /^(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{2}):(\d{2})(?::(\d{2}))?)?$/.exec(t);
  if (!abs) return null;
  const [, y, mo, d, h, mi, s] = abs.map((v) => (v === undefined ? 0 : Number(v)));
  return zonedTime(y!, mo!, d!, h!, mi!, s!, zone);
}

/** The range as two moments, or why it isn't one. */
export function resolveRange(range: RangeExpr, now: Date, zone: string): { since: Date; until: Date } | { error: string } {
  const since = parseTime(range.from, now, zone);
  const until = parseTime(range.to, now, zone);
  if (!since) return { error: `"${range.from}" is not a time. Use now, now-6h, or 2026-11-20 09:30.` };
  if (!until) return { error: `"${range.to}" is not a time. Use now, now-6h, or 2026-11-20 09:30.` };
  if (since >= until) return { error: "From must be before To." };
  return { since, until };
}

/** What the picker's button says: the quick range's name, or the two ends. */
export function rangeLabel(range: RangeExpr): string {
  const quick = range.to.trim() === "now" && QUICK_RANGES.find((q) => q.from === range.from.trim());
  return quick ? quick.label : `${range.from} to ${range.to}`;
}

/** One end of the absolute range: a text box, and a calendar button that opens the browser's date and time picker. */
function TimeField({ label, value, onChange, zone }: { label: string; value: string; onChange: (v: string) => void; zone: string }) {
  const picker = useRef<HTMLInputElement>(null);
  const open = () => {
    const el = picker.current;
    if (!el) return;
    const at = parseTime(value, new Date(), zone);
    el.value = at ? formatIn(at, zone).replace(" ", "T") : "";
    try {
      el.showPicker();
    } catch {
      el.focus();
    }
  };
  return (
    <label className="field trp__field">
      {label}
      <span className="trp__input">
        <input className="ctl mono" value={value} onChange={(e) => onChange(e.target.value)} spellCheck={false} />
        <button type="button" className="btn trp__cal" onClick={open} aria-label={`Pick the ${label.toLowerCase()} date and time`} title="Calendar">
          <Icon name="calendar" size={15} />
        </button>
        <input
          ref={picker}
          type="datetime-local"
          step={1}
          className="trp__native"
          tabIndex={-1}
          aria-hidden="true"
          onChange={(e) => e.target.value && onChange(e.target.value.replace("T", " ") + (e.target.value.length === 16 ? ":00" : ""))}
        />
      </span>
    </label>
  );
}

export function TimeRangePicker({
  value,
  onApply,
  keptHours,
  dim = false,
}: {
  value: RangeExpr;
  onApply: (range: RangeExpr) => void;
  /** How many hours of lines Aegis keeps: quick ranges past it are not offered, and an older From is warned about. */
  keptHours: number | null;
  /** Shown greyed while Live is on: the range then waits for Run query. */
  dim?: boolean;
}) {
  const { timeZone } = usePrefs();
  const zone = zoneOf(timeZone);
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState(value.from);
  const [to, setTo] = useState(value.to);
  const [search, setSearch] = useState("");
  const [error, setError] = useState<string | null>(null);
  const ref = useRef<HTMLDivElement>(null);
  const pop = useRef<HTMLDivElement>(null);
  // The panel opens under the button, left-aligned; when that would run off the right edge it lines up on the right.
  const [alignRight, setAlignRight] = useState(false);
  useLayoutEffect(() => {
    if (!open) return setAlignRight(false);
    const box = pop.current?.getBoundingClientRect();
    if (box && box.right > window.innerWidth - 8) setAlignRight(true);
  }, [open]);

  // Opening starts from the range in use.
  useEffect(() => {
    if (!open) return;
    setFrom(value.from);
    setTo(value.to);
    setError(null);
    setSearch("");
    const onDown = (e: MouseEvent) => !ref.current?.contains(e.target as Node) && setOpen(false);
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const apply = () => {
    const got = resolveRange({ from, to }, new Date(), zone);
    if ("error" in got) return setError(got.error);
    onApply({ from: from.trim(), to: to.trim() });
    setOpen(false);
  };
  const pick = (q: (typeof QUICK_RANGES)[number]) => {
    onApply({ from: q.from, to: "now" });
    setOpen(false);
  };

  const quick = QUICK_RANGES.filter((q) => keptHours === null || q.ms <= keptHours * HOUR).filter((q) => q.label.toLowerCase().includes(search.trim().toLowerCase()));
  const tooOld = (() => {
    if (keptHours === null) return false;
    const since = parseTime(from, new Date(), zone);
    return !!since && since.getTime() < Date.now() - keptHours * HOUR;
  })();
  const kept = keptHours === null ? null : keptHours % 24 === 0 ? `${keptHours / 24} day${keptHours === 24 ? "" : "s"}` : `${keptHours} hours`;

  return (
    <div className="menu trp" ref={ref}>
      <button type="button" className={`btn trp__btn ${dim ? "is-dim" : ""}`} onClick={() => setOpen(!open)} aria-expanded={open} aria-haspopup="dialog" title="Time range">
        <Icon name="clock" size={15} /> {rangeLabel(value)} <Icon name="chevron" size={14} />
      </button>
      {open && (
        <div ref={pop} className={`menu__pop trp__pop ${alignRight ? "trp__pop--right" : ""}`} role="dialog" aria-label="Time range">
          <div className="trp__abs">
            <h3>Absolute time range</h3>
            <TimeField label="From" value={from} onChange={setFrom} zone={zone} />
            <TimeField label="To" value={to} onChange={setTo} zone={zone} />
            {error && <p className="trp__err">{error}</p>}
            {!error && tooOld && kept && <p className="trp__warn">Aegis keeps the last {kept} of lines, so the range starts where they do. Earlier lines are only in Loki (Grafana).</p>}
            <button type="button" className="btn btn--primary" onClick={apply}>
              Apply time range
            </button>
            <p className="hint">Type now, now-6h, now-2d, or a date and time such as 2026-11-20 09:30. The calendar fills one in.</p>
          </div>
          <div className="trp__quick">
            <span className="trp__search">
              <Icon name="search" size={14} />
              <input className="ctl" placeholder="Search quick ranges" value={search} onChange={(e) => setSearch(e.target.value)} aria-label="Search quick ranges" />
            </span>
            <ul>
              {quick.map((q) => (
                <li key={q.from}>
                  <button type="button" className={`menu__item ${value.to === "now" && value.from === q.from ? "is-on" : ""}`} onClick={() => pick(q)}>
                    {q.label}
                  </button>
                </li>
              ))}
              {!quick.length && <li className="hint">No quick range matches.</li>}
            </ul>
          </div>
          <div className="trp__foot">
            <span>
              Times in <b>{timeZone.replace("US_", "US ")}</b> <span className="mono">({zone})</span>
            </span>
            <span className="hint">Change it under Display settings.</span>
          </div>
        </div>
      )}
    </div>
  );
}
