/* An application's log mapping and freshness schedule, under Catalog (story A-04). The mapping says where each line's
   level, component, entity, request id and HTTP status come from: a stream label, a field of a JSON line, or a regex's `value` group,
   the first that gives one. Until it's set, the application's logs aren't read. The schedule lists the tables it loads on
   a schedule, for missed-load alerts. Admins change them, with a recent sign-in and a reason. */

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchFreshness, fetchLogMapping, saveFreshness, saveLogMapping, type FieldSource, type FreshnessBody, type LogMappingBody } from "../api/catalog";
import { useHere } from "../console";
import { useSession } from "../session";
import { Chip, EmptyState, Failed, Icon, Loading, Since } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { SuggestFromLoki } from "./LogMappingSuggest";

const FIELDS: [keyof NonNullable<LogMappingBody["fields"]>, string, string][] = [
  ["level", "Level", "debug, info, warn, error or fatal, after the spellings below"],
  ["component", "Component", "the service or part of the application the line is from"],
  ["entity", "Entity", "what the line is about, such as a table; rules group incidents by it"],
  ["request_id", "Request id", "ties a request's lines together"],
  ["status", "HTTP status", "a request's response status: the statuses below are errors, any other 4xx a warning"],
];
/** What a mapping without `error_statuses` means. */
const DEFAULT_ERROR_STATUSES = ["5xx"];
const LEVELS = ["debug", "info", "warn", "error", "fatal"];

interface SourceForm {
  labels: string;
  json: string;
  regex: string;
}
const formOf = (s: FieldSource | undefined): SourceForm => ({ labels: (s?.labels ?? []).join(", "), json: (s?.json ?? []).join(", "), regex: s?.regex ?? "" });
const list = (text: string) =>
  text
    .split(",")
    .map((x) => x.trim())
    .filter(Boolean);
const sourceOf = (f: SourceForm): FieldSource => {
  const out: FieldSource = {};
  if (list(f.labels).length) out.labels = list(f.labels);
  if (list(f.json).length) out.json = list(f.json);
  if (f.regex.trim()) out.regex = f.regex.trim();
  return out;
};

function SourceRow({ value, onChange }: { value: SourceForm; onChange: (next: SourceForm) => void }) {
  return (
    <>
      <td>
        <input className="ctl mono" placeholder="level, severity" value={value.labels} onChange={(e) => onChange({ ...value, labels: e.target.value })} />
      </td>
      <td>
        <input className="ctl mono" placeholder="level" value={value.json} onChange={(e) => onChange({ ...value, json: e.target.value })} />
      </td>
      <td>
        <input className="ctl mono" placeholder="^(?P<value>INFO|ERROR)\b" value={value.regex} onChange={(e) => onChange({ ...value, regex: e.target.value })} />
      </td>
    </>
  );
}

function useSave() {
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  return async (title: string, body: string, call: (reason: string) => Promise<unknown>, done: string) => {
    const reason = await ask({ title, body, reason: "Reason", ok: "Save" });
    if (reason === null) return false;
    try {
      await withFreshSignIn(() => call(reason));
      toast(done, "ok");
      return true;
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
      return false;
    }
  };
}

export function LogMapping() {
  const { product } = useHere();
  const q = useQuery({ queryKey: ["log-mapping", product.key], queryFn: () => fetchLogMapping(product.key) });
  if (q.isError) return <Failed what="the log mapping" error={q.error} />;
  if (!q.data) return <Loading what="the log mapping" />;
  // Keyed by application too: another application's form (or a draft suggested for it) never carries over.
  return <MappingForm key={`${product.key}:${q.data.revision ?? 0}`} saved={q.data.body} meta={q.data} />;
}

/* The editor's rows for a mapping, and the mapping its rows make. */
const fieldsOf = (m: LogMappingBody | null) => Object.fromEntries(FIELDS.map(([k]) => [k, formOf(m?.fields?.[k])])) as Record<string, SourceForm>;
const attrsOf = (m: LogMappingBody | null) => Object.entries(m?.attributes ?? {}).map(([name, s]) => ({ name, ...formOf(s) }));
const levelsOf = (m: LogMappingBody | null) => Object.entries(m?.levels ?? {}).map(([spelling, level]) => ({ spelling, level }));
const statusesOf = (m: LogMappingBody | null) => (m?.error_statuses ?? DEFAULT_ERROR_STATUSES).join(", ");
const mappingOf = (
  fields: Record<string, SourceForm>,
  attrs: ReturnType<typeof attrsOf>,
  levels: ReturnType<typeof levelsOf>,
  statuses: string,
): LogMappingBody => {
  const errorStatuses = list(statuses.toLowerCase());
  return {
    fields: Object.fromEntries(FIELDS.map(([k]) => [k, sourceOf(fields[k] ?? formOf(undefined))])),
    attributes: Object.fromEntries(attrs.filter((a) => a.name.trim()).map((a) => [a.name.trim(), sourceOf(a)])),
    levels: Object.fromEntries(levels.filter((l) => l.spelling.trim()).map((l) => [l.spelling.trim().toLowerCase(), l.level])),
    // Only when it isn't the default, so a mapping that never set it stays as it was.
    ...(errorStatuses.join(",") === DEFAULT_ERROR_STATUSES.join(",") ? {} : { error_statuses: errorStatuses }),
  };
};

function MappingForm({ saved, meta }: { saved: LogMappingBody | null; meta: { revision: number | null; updated_by: string | null; updated_at: string | null } }) {
  const { product } = useHere();
  const { can } = useSession();
  const { ask } = useOverlays();
  const queries = useQueryClient();
  const save = useSave();
  const [fields, setFields] = useState(() => fieldsOf(saved));
  const [attrs, setAttrs] = useState(() => attrsOf(saved));
  const [levels, setLevels] = useState(() => levelsOf(saved));
  const [statuses, setStatuses] = useState(() => statusesOf(saved));
  const [drafted, setDrafted] = useState(false);

  const body = (): LogMappingBody => mappingOf(fields, attrs, levels, statuses);
  const unsaved = () => JSON.stringify(body()) !== JSON.stringify(mappingOf(fieldsOf(saved), attrsOf(saved), levelsOf(saved), statusesOf(saved)));
  /** Puts a suggested mapping in the editor, unsaved; asks first when that would replace unsaved changes. */
  const takeDraft = async (draft: LogMappingBody) => {
    if (unsaved()) {
      const go = await ask({
        title: "Replace your unsaved changes?",
        body: "The editor has changes that aren't saved. The suggested mapping replaces them; nothing is saved either way.",
        ok: "Replace them",
        tone: "bad",
      });
      if (go === null) return false;
    }
    setFields(fieldsOf(draft));
    setAttrs(attrsOf(draft));
    setLevels(levelsOf(draft));
    setStatuses(statusesOf(draft));
    setDrafted(true);
    return true;
  };
  const submit = async () => {
    const ok = await save(
      `Save ${product.name}'s log mapping?`,
      "The signals service starts reading with it within a minute.",
      (reason) => saveLogMapping(product.key, body(), reason),
      "Log mapping saved.",
    );
    if (ok) void queries.invalidateQueries({ queryKey: ["log-mapping", product.key] });
  };

  return (
    <section className="panel">
      <div className="panel__head">
        <h2>How {product.name}'s log lines are read</h2>
        {meta.revision ? (
          <span className="panel__meta">
            saved by {meta.updated_by} <Since iso={meta.updated_at ?? ""} /> · revision {meta.revision}
          </span>
        ) : (
          <Chip tone="warn">Not set: its logs aren't read</Chip>
        )}
      </div>
      {!saved && (
        <EmptyState icon="clip" title="No log mapping yet" action={{ label: "Open the add-an-app checklist", to: "/settings/add-app" }}>
          Without a mapping Aegis cannot read this application's logs. Fill in the fields below, or follow the checklist.
        </EmptyState>
      )}
      <p className="small">
        For each field the first source that gives a value wins: a stream label, then a field of the line when it is JSON, then the
        named group <span className="mono">value</span> of a regex over the line. Lists are comma-separated.
      </p>
      {can.admin && <SuggestFromLoki onUse={takeDraft} />}
      {drafted && (
        <div className="banner banner--warn" role="status" style={{ marginBottom: 8 }}>
          <Icon name="alert" size={18} />
          <div className="banner__body">
            <b>The suggested mapping is in the editor, not saved.</b> Check it, then save the mapping with a reason.
          </div>
        </div>
      )}
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Field</th>
              <th scope="col">Stream labels</th>
              <th scope="col">JSON keys</th>
              <th scope="col">Regex</th>
            </tr>
          </thead>
          <tbody>
            {FIELDS.map(([k, label, hint]) => (
              <tr key={k}>
                <td>
                  <b>{label}</b>
                  <span className="sub">{hint}</span>
                </td>
                <SourceRow value={fields[k] ?? formOf(undefined)} onChange={(next) => setFields({ ...fields, [k]: next })} />
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h3 style={{ marginTop: 12 }}>Extra attributes for rules to match on</h3>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Name</th>
              <th scope="col">Stream labels</th>
              <th scope="col">JSON keys</th>
              <th scope="col">Regex</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            {attrs.map((a, n) => (
              <tr key={n}>
                <td>
                  <input className="ctl mono" placeholder="event" value={a.name} onChange={(e) => setAttrs(attrs.map((x, k) => (k === n ? { ...x, name: e.target.value } : x)))} />
                </td>
                <SourceRow value={a} onChange={(next) => setAttrs(attrs.map((x, k) => (k === n ? { ...x, ...next } : x)))} />
                <td className="num">
                  <button className="btn btn--sm" onClick={() => setAttrs(attrs.filter((_, k) => k !== n))}>
                    <Icon name="x" />
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <button className="btn btn--sm" style={{ marginTop: 6 }} onClick={() => setAttrs([...attrs, { name: "", labels: "", json: "", regex: "" }])}>
        <Icon name="plus" /> Add an attribute
      </button>

      <h3 style={{ marginTop: 12 }}>Other spellings of levels</h3>
      <div className="stack" style={{ gap: 6 }}>
        {levels.map((l, n) => (
          <div key={n} className="row">
            <input className="ctl mono" style={{ maxWidth: 160 }} placeholder="warning" value={l.spelling} onChange={(e) => setLevels(levels.map((x, k) => (k === n ? { ...x, spelling: e.target.value } : x)))} />
            <span className="muted">is</span>
            <select className="ctl" style={{ maxWidth: 120 }} value={l.level} onChange={(e) => setLevels(levels.map((x, k) => (k === n ? { ...x, level: e.target.value } : x)))}>
              {(LEVELS.includes(l.level) ? LEVELS : [l.level, ...LEVELS]).map((v) => (
                <option key={v}>{v}</option>
              ))}
            </select>
            <button className="btn btn--sm" onClick={() => setLevels(levels.filter((_, k) => k !== n))}>
              <Icon name="x" />
            </button>
          </div>
        ))}
        <div>
          <button className="btn btn--sm" onClick={() => setLevels([...levels, { spelling: "", level: "warn" }])}>
            <Icon name="plus" /> Add a spelling
          </button>
        </div>
      </div>

      <h3 style={{ marginTop: 12 }}>HTTP statuses that are errors</h3>
      <p className="hint">
        With an HTTP status source above, a line with one of these statuses is an error, and a new one opens an incident. Any
        other 4xx is a warning: counted in Log Patterns, never an incident. Classes such as 5xx or 4xx, or codes such as 401,
        comma-separated. Usually 5xx; add 4xx only where your own frontend is the only caller.
      </p>
      <input
        className="ctl mono"
        style={{ maxWidth: 320 }}
        aria-label="HTTP statuses that are errors"
        placeholder="5xx"
        value={statuses}
        onChange={(e) => setStatuses(e.target.value)}
      />
      {can.admin && (
        <div className="row" style={{ marginTop: 12 }}>
          <button className="btn btn--primary" onClick={() => void submit()}>
            <Icon name="check" /> Save the mapping
          </button>
        </div>
      )}
    </section>
  );
}

export function Freshness() {
  const { product } = useHere();
  const q = useQuery({ queryKey: ["freshness-schedule", product.key], queryFn: () => fetchFreshness(product.key) });
  if (q.isError) return <Failed what="the freshness schedule" error={q.error} />;
  if (!q.data) return <Loading what="the freshness schedule" />;
  return <FreshnessForm key={q.data.revision ?? 0} saved={q.data.body} />;
}

function FreshnessForm({ saved }: { saved: FreshnessBody | null }) {
  const { product } = useHere();
  const { can } = useSession();
  const queries = useQueryClient();
  const save = useSave();
  const [rows, setRows] = useState(() =>
    (saved?.tables ?? []).map((t) => ({ entity: t.entity, every: String(t.every_minutes), grace: String(t.grace_minutes), event: t.event ?? "load.finished" })),
  );
  const set = (n: number, k: keyof (typeof rows)[number], v: string) => setRows(rows.map((r, i) => (i === n ? { ...r, [k]: v } : r)));
  const submit = async () => {
    const body: FreshnessBody = {
      tables: rows
        .filter((r) => r.entity.trim())
        .map((r) => ({ entity: r.entity.trim(), every_minutes: Number(r.every), grace_minutes: Number(r.grace), event: r.event.trim() || "load.finished" })),
    };
    const ok = await save(
      `Save ${product.name}'s freshness schedule?`,
      `${body.tables.length} table${body.tables.length === 1 ? "" : "s"}. A table whose last finished load is older than its interval and grace opens an incident.`,
      (reason) => saveFreshness(product.key, body, reason),
      "Freshness schedule saved.",
    );
    if (ok) {
      void queries.invalidateQueries({ queryKey: ["freshness-schedule", product.key] });
      void queries.invalidateQueries({ queryKey: ["health"] });
    }
  };
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>Tables {product.name} loads on a schedule</h2>
      </div>
      <p className="small">
        Checked once a table's first finished load has been seen, so a restart never makes every table look late. System Health shows each
        one's last load.
      </p>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Table (as its lines' entity)</th>
              <th scope="col">Every (minutes)</th>
              <th scope="col">Grace (minutes)</th>
              <th scope="col">Event that marks a finished load</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            {rows.map((r, n) => (
              <tr key={n}>
                <td>
                  <input className="ctl mono" placeholder="INV_SUPPLY" value={r.entity} onChange={(e) => set(n, "entity", e.target.value)} />
                </td>
                <td>
                  <input className="ctl" type="number" min={1} value={r.every} onChange={(e) => set(n, "every", e.target.value)} />
                </td>
                <td>
                  <input className="ctl" type="number" min={0} value={r.grace} onChange={(e) => set(n, "grace", e.target.value)} />
                </td>
                <td>
                  <input className="ctl mono" value={r.event} onChange={(e) => set(n, "event", e.target.value)} />
                </td>
                <td className="num">
                  <button className="btn btn--sm" onClick={() => setRows(rows.filter((_, k) => k !== n))}>
                    <Icon name="x" />
                  </button>
                </td>
              </tr>
            ))}
            {!rows.length && (
              <tr>
                <td colSpan={5}>
                  <EmptyState bare icon="clip" title="No tables: nothing is checked for missed loads.">
                    List a table and how often it should load; Aegis then raises an incident when a load is missed.
                  </EmptyState>
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <div className="row" style={{ marginTop: 8 }}>
        <button className="btn btn--sm" onClick={() => setRows([...rows, { entity: "", every: "60", grace: "15", event: "load.finished" }])}>
          <Icon name="plus" /> Add a table
        </button>
        <span className="spacer" />
        {can.admin && (
          <button className="btn btn--primary" onClick={() => void submit()}>
            <Icon name="check" /> Save the schedule
          </button>
        )}
      </div>
    </section>
  );
}
