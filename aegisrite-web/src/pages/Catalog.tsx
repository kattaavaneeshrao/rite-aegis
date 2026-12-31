/* Catalog (the prototype's catalog): an application's rules and actions. Nothing loads by itself (story A-03): an Admin
   imports a pack file here, after seeing what it would add and change, or adds and changes rules and actions one at a
   time. Each save needs a recent sign-in and a reason, and is audited. */

import { useEffect, useRef, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { actionPath, fetchFaultSuggestions, importPack, saveAction, saveRule, type FaultDraft, type PackImported } from "../api/catalog";
import { fetchActions, fetchRules, type CatalogAction, type CatalogRule } from "../api/incidents";
import { fetchTypes } from "../api/maps";
import { usePendingFixRecords } from "../api/queries";
import { useHere } from "../console";
import { useSession } from "../session";
import { Chip, Failed, Icon, Loading, Prio, TierChip, EmptyState } from "../ui/kit";
import { SuggestedFaults } from "./SuggestedFaults";
import { useOverlays } from "../ui/overlays";
import { FixRecords } from "./FixRecords";
import { Knowledge } from "./Knowledge";
import { Freshness, LogMapping } from "./LogSettings";

const TIERS = ["auto", "approve", "human", "investigate"];
const PRIORITIES = ["CRITICAL", "HIGH", "MEDIUM", "LOW"];
const BOX_KINDS = ["frontend", "backend", "app", "database", "bus", "sftp", "saas"];
const NEW_DETECTION = { grouping_window_seconds: 900, match: { level: ["error"], message_regex: "" }, entity: "entity_id" };
const NEW_SCHEMA = { type: "object", properties: { table: { type: "string" } }, required: ["table"] };

const json = (v: unknown) => JSON.stringify(v, null, 2);
const parsed = (text: string, what: string): Record<string, unknown> => {
  let value: unknown;
  try {
    value = JSON.parse(text);
  } catch (err) {
    throw new Error(`${what} isn't valid JSON: ${err instanceof Error ? err.message : String(err)}`);
  }
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error(`${what} must be a JSON object`);
  return value as Record<string, unknown>;
};

export function Catalog() {
  const navigate = useNavigate();
  const raw = useParams().tab ?? "";
  const tab = ["actions", "log-mapping", "freshness", "knowledge", "fix-records", "suggested-faults"].includes(raw) ? raw : "rules";
  const { product } = useHere();
  const { can } = useSession();
  const rules = useQuery({ queryKey: ["rules", product.key], queryFn: () => fetchRules(product.key) });
  const fixRecords = usePendingFixRecords(product.key, can.approve || can.admin);
  const suggested = useQuery({
    queryKey: ["fault-suggestions", product.key, "pending"],
    queryFn: () => fetchFaultSuggestions(product.key, "pending"),
    refetchInterval: 60_000,
  });
  return (
    <>
      <div className="page-head">
        <h1>Catalog</h1>
      </div>
      <p className="lede">
        The rules Aegis recognises {product.name}'s faults by, the actions it may propose to fix them, how its log lines are read,
        which tables it loads on a schedule, and the knowledge the agents search. They come from a pack file an Admin imports, and are changed here; which actions may run
        is the allow-list under Governance. Fix records are what Verify learned from fixes that held: a person approves them into the knowledge base.
      </p>
      {can.admin && <ImportPack />}
      <div className="tabs" style={{ marginTop: 16 }}>
        {[
          ["rules", "Rules"],
          ["actions", "Actions"],
          ["log-mapping", "Log mapping"],
          ["freshness", "Freshness"],
          ["knowledge", "Knowledge"],
          ["fix-records", `Fix records${fixRecords.data?.length ? ` (${fixRecords.data.length})` : ""}`],
          ["suggested-faults", `Suggested faults${suggested.data?.length ? ` (${suggested.data.length})` : ""}`],
        ].map(([id, label]) => (
          <button key={id} className={`tab ${tab === id ? "is-on" : ""}`} onClick={() => navigate(`/catalog/${id}`)}>
            {label}
          </button>
        ))}
      </div>
      {tab === "fix-records" ? (
        <FixRecords />
      ) : tab === "suggested-faults" ? (
        <SuggestedFaults />
      ) : tab === "knowledge" ? (
        <Knowledge />
      ) : tab === "log-mapping" ? (
        <LogMapping />
      ) : tab === "freshness" ? (
        <Freshness />
      ) : rules.isError ? (
        <Failed what="the rules" error={rules.error} />
      ) : !rules.data ? (
        <Loading what="the catalog" />
      ) : tab === "actions" ? (
        <Actions />
      ) : (
        <Rules rules={rules.data} />
      )}
    </>
  );
}

/** Importing a pack file: what it would change first, then the import. */
function ImportPack() {
  const { product } = useHere();
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [file, setFile] = useState<{ name: string; pack: unknown } | null>(null);
  const [preview, setPreview] = useState<PackImported | null>(null);
  const [problem, setProblem] = useState<string | null>(null);

  const choose = async (picked: File | undefined) => {
    setPreview(null);
    setProblem(null);
    setFile(null);
    if (!picked) return;
    try {
      const pack: unknown = JSON.parse(await picked.text());
      setFile({ name: picked.name, pack });
      setPreview(await withFreshSignIn(() => importPack(product.key, pack, "Checking a pack file before importing it", true)));
    } catch (err) {
      setProblem(err instanceof Error ? err.message : String(err));
    }
  };
  const run = async () => {
    if (!file || !preview) return;
    const reason = await ask({
      title: `Import ${preview.written_for}'s pack ${preview.version} into ${product.name}?`,
      body: `${preview.changes.length} change${preview.changes.length === 1 ? "" : "s"}. Nothing is disabled; rules and actions added here stay.`,
      reason: "Reason",
      ok: "Import",
    });
    if (reason === null) return;
    try {
      const done = await withFreshSignIn(() => importPack(product.key, file.pack, reason, false));
      toast(`${done.product} ${done.version} imported: ${done.changes.length} change${done.changes.length === 1 ? "" : "s"}. ${done.knowledge ?? ""}`, done.knowledge?.startsWith("Not sent") ? "warn" : "ok");
      void queries.invalidateQueries({ queryKey: ["knowledge", product.key] });
      setFile(null);
      setPreview(null);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["rules", product.key] });
      void queries.invalidateQueries({ queryKey: ["actions", product.key] });
    }
  };

  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="plus" /> Import a pack file
        </h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      <p className="small">
        A pack file (<span className="mono">.json</span>, any name): faults, actions and log settings. It goes into {product.name}, whichever
        application it was written for. Aegis checks it and shows what it would add and change before anything is saved. RiteSync's is{" "}
        <span className="mono">backend/packs/ritesync/RITESYNC.aegis-pack.json</span>.
      </p>
      <input className="ctl" type="file" accept=".json,application/json" onChange={(e) => void choose(e.target.files?.[0])} />
      {problem && (
        <div className="banner banner--bad" style={{ marginTop: 8 }}>
          <Icon name="octagon" size={18} />
          <div className="banner__body">
            <b>This file can't be imported.</b> {problem}
          </div>
        </div>
      )}
      {preview && file && (
        <div className="inset" style={{ marginTop: 8 }}>
          <b>
            {file.name}: {preview.written_for}'s pack {preview.version}
            {preview.written_for !== product.key ? ` (written for ${preview.written_for}; it goes into ${product.key})` : ""}
          </b>
          {preview.changes.length ? (
            <ul className="bul small">
              {preview.changes.map((c) => (
                <li key={c}>{c}</li>
              ))}
            </ul>
          ) : (
            <p className="hint">Nothing to change: the catalog already has all of it.</p>
          )}
          <div className="row" style={{ marginTop: 8 }}>
            <button className="btn btn--sm btn--primary" disabled={!preview.changes.length} onClick={() => void run()}>
              Import
            </button>
            <button className="btn btn--sm" onClick={() => (setFile(null), setPreview(null))}>
              Cancel
            </button>
          </div>
        </div>
      )}
    </section>
  );
}

function Rules({ rules }: { rules: CatalogRule[] }) {
  const { product } = useHere();
  const { can } = useSession();
  const [editing, setEditing] = useState<CatalogRule | "new" | null>(null);
  return (
    <>
      {can.admin && (
        <div className="row" style={{ marginBottom: 12 }}>
          <button className="btn btn--sm btn--primary" onClick={() => setEditing("new")}>
            <Icon name="plus" /> New rule
          </button>
          <span className="hint">Every other rule here is a known fault. U01 and U02 are the platform's, for unknown faults (problems no known fault describes), and can't be changed.</span>
        </div>
      )}
      {editing && <RuleEditor key={editing === "new" ? "new" : editing.code} rule={editing === "new" ? null : editing} close={() => setEditing(null)} />}
      {!rules.filter((r) => r.detection).length && (
        <EmptyState title={`${product.name} has no rules of its own yet.`}>Import its pack file above, or add rules one at a time.</EmptyState>
      )}
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Fault</th>
              <th scope="col">Title</th>
              <th scope="col">Component</th>
              <th scope="col">Default handling</th>
              <th scope="col">Priority</th>
              <th scope="col">Action or plan</th>
              <th scope="col">Enabled</th>
              <th scope="col">From</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            {rules.map((r) => (
              <tr key={r.code}>
                <td className="mono">{r.code}</td>
                <td>{r.name}</td>
                <td className="small">{r.component}</td>
                <td>
                  <TierChip t={r.default_tier} />
                </td>
                <td>
                  <Prio p={r.default_priority} />
                </td>
                <td className="mono small">
                  {r.action_code ?? (r.action_plan?.length ? r.action_plan.map((s) => s.code).join(" → ") : <span className="muted">none</span>)}
                </td>
                <td>{r.enabled ? <Chip tone="ok">On</Chip> : <Chip>Off</Chip>}</td>
                <td className="mono small">{r.pack_version}</td>
                <td className="num">
                  {can.admin && r.detection && (
                    <button className="btn btn--sm" onClick={() => setEditing(r)}>
                      Change
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}

/** A form that opens above the table scrolls into view, so "Change" on a row further down shows it. */
function useOpenedInView() {
  const ref = useRef<HTMLElement>(null);
  useEffect(() => ref.current?.scrollIntoView({ behavior: "smooth", block: "start" }), []);
  return ref;
}

/** A known fault drafted from a fixed unknown fault: the rule form opens with its values. */
export interface RuleDraft {
  code: string;
  values: FaultDraft;
  /** Where it came from, for the form's heading: the incident's key. */
  from: string;
}

export function RuleEditor({
  rule,
  draft,
  close,
  onSaved,
}: {
  rule: CatalogRule | null;
  draft?: RuleDraft;
  close: () => void;
  onSaved?: (code: string) => Promise<void> | void;
}) {
  const opened = useOpenedInView();
  const { product } = useHere();
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const actions = useQuery({ queryKey: ["actions", product.key], queryFn: () => fetchActions(product.key), staleTime: 300_000 });
  const start = rule ?? draft?.values ?? null;
  const [code, setCode] = useState(rule?.code ?? draft?.code ?? "");
  const [name, setName] = useState(start?.name ?? "");
  const [component, setComponent] = useState(start?.component ?? "");
  const [signature, setSignature] = useState(start?.signature ?? "");
  const [tier, setTier] = useState(start?.default_tier ?? "approve");
  const [priority, setPriority] = useState(start?.default_priority ?? "MEDIUM");
  const [plan, setPlan] = useState<{ code: string; parameters: string }[]>(
    (start?.action_plan ?? []).map((s) => ({ code: s.code, parameters: json(s.parameters) })),
  );
  const [detection, setDetection] = useState(json(start?.detection ?? NEW_DETECTION));
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setError(null);
    let body;
    try {
      body = {
        name,
        component,
        signature,
        default_tier: tier,
        default_priority: priority,
        action_plan: plan.map((s, n) => ({ code: s.code, parameters: parsed(s.parameters || "{}", `Step ${n + 1}'s parameters`) as Record<string, string> })),
        detection: parsed(detection, "The detection"),
      };
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return;
    }
    const target = code.trim().toUpperCase();
    const reason = await ask({ title: rule ? `Save ${target}?` : `Add ${target}?`, body: "The pre-filter uses it within a minute.", reason: "Reason", ok: "Save" });
    if (reason === null) return;
    try {
      const saved = await withFreshSignIn(() => saveRule(product.key, target, { ...body, reason }));
      toast(`${target} saved. ${saved.knowledge}.`, saved.knowledge.startsWith("Not sent") ? "warn" : "ok");
      await onSaved?.(target);
      close();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      void queries.invalidateQueries({ queryKey: ["rules", product.key] });
    }
  };

  return (
    <section className="panel" style={{ marginBottom: 12 }} ref={opened}>
      <div className="panel__head">
        <h2>{rule ? `Change ${rule.code}` : draft ? `New known fault from ${draft.from}` : "New rule"}</h2>
        <span className="spacer" />
        <button className="btn btn--sm" onClick={close}>
          Close
        </button>
      </div>
      {draft && (
        <p className="hint">
          Filled in from the fixed incident. Check the title, the log pattern and the fix, change anything that is wrong, then save it
          as a known fault.
        </p>
      )}
      <div className="grid2">
        <div className="form">
          {!rule && (
            <label className="field">
              Code
              <input className="ctl mono" placeholder="F37" value={code} maxLength={4} onChange={(e) => setCode(e.target.value.toUpperCase())} />
              <span className="field__hint">F and two or three digits.</span>
            </label>
          )}
          <label className="field">
            Title
            <input className="ctl" value={name} maxLength={128} onChange={(e) => setName(e.target.value)} />
          </label>
          <label className="field">
            Component
            <input className="ctl" value={component} maxLength={64} onChange={(e) => setComponent(e.target.value)} />
          </label>
          <label className="field">
            What it looks like
            <textarea className="ctl" rows={3} value={signature} onChange={(e) => setSignature(e.target.value)} />
          </label>
          <div className="row">
            <label className="field" style={{ flex: 1 }}>
              Default handling
              <select className="ctl" value={tier} onChange={(e) => setTier(e.target.value)}>
                {TIERS.map((t) => (
                  <option key={t}>{t}</option>
                ))}
              </select>
            </label>
            <label className="field" style={{ flex: 1 }}>
              Priority
              <select className="ctl" value={priority} onChange={(e) => setPriority(e.target.value)}>
                {PRIORITIES.map((p) => (
                  <option key={p}>{p}</option>
                ))}
              </select>
            </label>
          </div>
          <div className="field">
            Its fix, in order, under one approval
            {plan.map((step, n) => (
              <div key={n} className="row" style={{ alignItems: "flex-start", flexWrap: "nowrap" }}>
                <select className="ctl mono" style={{ maxWidth: 110 }} value={step.code} onChange={(e) => setPlan(plan.map((s, k) => (k === n ? { ...s, code: e.target.value } : s)))}>
                  {(actions.data ?? []).map((a) => (
                    <option key={a.code} value={a.code}>
                      {a.code}
                    </option>
                  ))}
                </select>
                <textarea
                  className="ctl mono"
                  rows={2}
                  style={{ flex: 1 }}
                  value={step.parameters}
                  onChange={(e) => setPlan(plan.map((s, k) => (k === n ? { ...s, parameters: e.target.value } : s)))}
                />
                <button className="btn btn--sm" onClick={() => setPlan(plan.filter((_, k) => k !== n))}>
                  <Icon name="x" />
                </button>
              </div>
            ))}
            <div className="row">
              <button
                className="btn btn--sm"
                disabled={!actions.data?.length}
                onClick={() => setPlan([...plan, { code: actions.data?.[0]?.code ?? "", parameters: '{"table": "{entity}"}' }])}
              >
                <Icon name="plus" /> Add a step
              </button>
              <span className="field__hint">
                {actions.data?.length
                  ? "Parameters may use {entity}, {product}, {environment}, {rule} and the named groups of the pattern."
                  : "Add the application's actions first."}
              </span>
            </div>
          </div>
        </div>
        <label className="field">
          How Aegis recognises it in the logs
          <textarea className="ctl mono" rows={18} value={detection} onChange={(e) => setDetection(e.target.value)} />
          <span className="field__hint">
            The fault catalog's detection block: match (level, component, labels, message_regex), entity, threshold, grouping_window_seconds and
            enabled. Turning a rule off is <span className="mono">"enabled": false</span>.
          </span>
        </label>
      </div>
      {error && <p className="field__error">{error}</p>}
      <div className="row" style={{ marginTop: 8 }}>
        <button className="btn btn--primary" disabled={!/^F[0-9]{2,3}$/.test(code.trim().toUpperCase()) || !name.trim() || !component.trim() || !signature.trim()} onClick={() => void save()}>
          <Icon name="check" /> Save
        </button>
      </div>
    </section>
  );
}

function Actions() {
  const { product } = useHere();
  const { can } = useSession();
  const actions = useQuery({ queryKey: ["actions", product.key], queryFn: () => fetchActions(product.key), staleTime: 300_000 });
  const types = useQuery({ queryKey: ["maps", "types"], queryFn: fetchTypes, staleTime: 600_000 });
  const [editing, setEditing] = useState<CatalogAction | "new" | null>(null);
  const typeName = (k: string) => types.data?.types.find((t) => t.key === k)?.name ?? k;
  if (actions.isError) return <Failed what="the actions" error={actions.error} />;
  if (!actions.data) return <Loading what="the actions" />;
  return (
    <div className="stack">
      {can.admin && (
        <div className="row">
          <button className="btn btn--sm btn--primary" onClick={() => setEditing("new")}>
            <Icon name="plus" /> New action
          </button>
          <span className="hint">Each is a call to the application's Action endpoint, {actionPath("A01")} and so on.</span>
        </div>
      )}
      {editing && <ActionEditor key={editing === "new" ? "new" : editing.code} action={editing === "new" ? null : editing} close={() => setEditing(null)} />}
      {!actions.data.length && (
        <EmptyState title={`${product.name} has no actions yet.`}>Import its pack file above, or add actions one at a time.</EmptyState>
      )}
      {actions.data.map((a) => (
        <section key={a.code} className="panel">
          <div className="panel__head">
            <h2>
              <span className="mono">{a.code}</span> {a.name}
            </h2>
            {a.enabled ? <Chip tone="ok">Enabled</Chip> : <Chip>Disabled</Chip>}
            {!!a.affects.length && <span className="panel__meta">changes {a.affects.map(typeName).join(" and ")} boxes · {a.pack_version}</span>}
            <span className="spacer" />
            {can.admin && (
              <button className="btn btn--sm" onClick={() => setEditing(a)}>
                Change
              </button>
            )}
          </div>
          <p className="small">{a.description}</p>
          <table className="kv">
            <tbody>
              <tr>
                <th scope="row">Precondition</th>
                <td>{a.precondition}</td>
              </tr>
              <tr>
                <th scope="row">Verified by</th>
                <td>{a.verification}</td>
              </tr>
              <tr>
                <th scope="row">Rollback</th>
                <td>{a.rollback}</td>
              </tr>
            </tbody>
          </table>
        </section>
      ))}
    </div>
  );
}

function ActionEditor({ action, close }: { action: CatalogAction | null; close: () => void }) {
  const opened = useOpenedInView();
  const { product } = useHere();
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [code, setCode] = useState(action?.code ?? "");
  const [f, setF] = useState({
    name: action?.name ?? "",
    description: action?.description ?? "",
    preview: action?.preview ?? "",
    precondition: action?.precondition ?? "",
    verification: action?.verification ?? "",
    rollback: action?.rollback ?? "",
    affected: (action?.affected_systems ?? []).join(", "),
  });
  const [schema, setSchema] = useState(json(action?.parameters_schema ?? NEW_SCHEMA));
  const [affects, setAffects] = useState<string[]>(action?.affects ?? ["backend"]);
  const [enabled, setEnabled] = useState(action?.enabled ?? true);
  const [error, setError] = useState<string | null>(null);
  const set = (k: keyof typeof f, v: string) => setF((x) => ({ ...x, [k]: v }));
  const target = code.trim().toUpperCase();

  const save = async () => {
    setError(null);
    let parameters_schema;
    try {
      parameters_schema = parsed(schema, "The parameters schema");
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      return;
    }
    const reason = await ask({ title: action ? `Save ${target}?` : `Add ${target}?`, body: "Which actions may run is still the allow-list under Governance.", reason: "Reason", ok: "Save" });
    if (reason === null) return;
    try {
      await withFreshSignIn(() =>
        saveAction(product.key, target, {
          name: f.name,
          description: f.description,
          preview: f.preview,
          endpoint_path: actionPath(target),
          parameters_schema,
          precondition: f.precondition,
          verification: f.verification,
          rollback: f.rollback,
          affected_systems: f.affected
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean),
          affects,
          enabled,
          reason,
        }),
      );
      toast(`${target} saved.`, "ok");
      close();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      void queries.invalidateQueries({ queryKey: ["actions", product.key] });
    }
  };

  const text = (k: keyof typeof f, label: string, rows = 0) => (
    <label className="field">
      {label}
      {rows ? (
        <textarea className="ctl" rows={rows} value={f[k]} onChange={(e) => set(k, e.target.value)} />
      ) : (
        <input className="ctl" value={f[k]} onChange={(e) => set(k, e.target.value)} />
      )}
    </label>
  );
  return (
    <section className="panel" ref={opened}>
      <div className="panel__head">
        <h2>{action ? `Change ${action.code}` : "New action"}</h2>
        <span className="spacer" />
        <button className="btn btn--sm" onClick={close}>
          Close
        </button>
      </div>
      <div className="grid2">
        <div className="form">
          {!action && (
            <label className="field">
              Code
              <input className="ctl mono" placeholder="A07" value={code} maxLength={4} onChange={(e) => setCode(e.target.value.toUpperCase())} />
              <span className="field__hint">A and two or three digits. Aegis calls {actionPath(target || "A07")} on the Action endpoint.</span>
            </label>
          )}
          {text("name", "Name")}
          {text("description", "What it does", 2)}
          <label className="field">
            The call in words
            <input className="ctl" value={f.preview} onChange={(e) => set("preview", e.target.value)} placeholder="Re-queue {table}" />
            <span className="field__hint">Shown on the approval. {"{param}"} is a parameter; {"{param|text}"} shows the text when it isn't given.</span>
          </label>
          {text("precondition", "Precondition", 2)}
          {text("verification", "Verified by", 2)}
          {text("rollback", "If it goes wrong", 2)}
          {text("affected", "Affected systems (comma-separated)")}
          <div className="field">
            Changes these kinds of box on the map
            <div className="row" style={{ gap: 12 }}>
              {BOX_KINDS.map((k) => (
                <label key={k} className="row small" style={{ gap: 4 }}>
                  <input type="checkbox" checked={affects.includes(k)} onChange={(e) => setAffects(e.target.checked ? [...affects, k] : affects.filter((x) => x !== k))} />
                  {k}
                </label>
              ))}
            </div>
          </div>
          <label className="row small" style={{ cursor: "pointer" }}>
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Enabled
          </label>
        </div>
        <label className="field">
          Parameters (JSON Schema)
          <textarea className="ctl mono" rows={18} value={schema} onChange={(e) => setSchema(e.target.value)} />
          <span className="field__hint">The parameters the application's endpoint takes; the preview may only name these.</span>
        </label>
      </div>
      {error && <p className="field__error">{error}</p>}
      <div className="row" style={{ marginTop: 8 }}>
        <button
          className="btn btn--primary"
          disabled={!/^A[0-9]{2,3}$/.test(target) || !f.name.trim() || !f.description.trim() || !f.preview.trim() || !affects.length}
          onClick={() => void save()}
        >
          <Icon name="check" /> Save
        </button>
      </div>
    </section>
  );
}
