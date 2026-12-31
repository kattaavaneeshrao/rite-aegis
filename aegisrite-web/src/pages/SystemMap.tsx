/* The System Map (the prototype's systemMap): the saved map with what Aegis sees, and for Admins the editor. The
   palette, the inspector's settings and the checks all come from the backend's component types (GET /maps/types), so
   the editor shows exactly the settings the backend validates. */

import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchMap, fetchTypes, newId, type Component, type ComponentType, type DraftComponent, type FieldSpec, type MapDocument, type MapRead } from "../api/maps";
import { allowHttpHost, hostToAllow, httpHostsKey } from "../api/network";
import { useIncidents } from "../api/queries";
import { useHere } from "../console";
import { incidentTitle } from "../incidents/wording";
import { Canvas, MAP_STATE, shownOf, type Shown } from "../map/Canvas";
import { useMapSetup } from "../ask/context";
import { useDraft } from "../map/useDraft";
import { useSession } from "../session";
import { Chip, Failed, Icon, Loading, Prio, rel } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { DbGrantHelp } from "../map/DbGrantHelp";
import { LogsNotReadBanner } from "../ui/LogsNotRead";

const GROUPS: [ComponentType["group"][], string][] = [
  [["monitored"], "Your application"],
  [["needed"], "What Aegis needs"],
  [["integration"], "Who to tell"],
];
const SECTION_OF: Record<string, "connection" | "watch" | "owner"> = {
  owner: "owner", owner_contact: "owner", default_owner: "owner", default_owner_contact: "owner",
  components: "watch", rules: "watch", probe_seconds: "watch", consumer_group: "watch", max_lag: "watch",
};
const SECTIONS: ["connection" | "watch" | "owner", string][] = [
  ["connection", "Connection"],
  ["watch", "What Aegis watches"],
  ["owner", "Owner"],
];
const shown = (values: Record<string, unknown>, f: FieldSpec) => !f.when || values[f.when[0]] === f.when[1];
const listOf = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : String(v ?? "").split(",")).map((s) => s.trim()).filter(Boolean);

export function SystemMap() {
  const { product, env } = useHere();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const live = useQuery({ queryKey: ["maps", product.key, env.key], queryFn: () => fetchMap(product.key, env.key), refetchInterval: 15_000 });
  const typesQ = useQuery({ queryKey: ["maps", "types"], queryFn: fetchTypes, staleTime: 600_000 });
  const incidents = useIncidents({ product: product.key, environment: env.key, scope: "environment", state: "open" });
  const editor = useDraft(product.key, env.key, (m) => toast(m, "bad"));
  // While an Admin edits, Ask Aegis helps set up this map and reloads the draft after applying a proposal.
  useMapSetup(!!editor.doc && !!editor.draft && can.admin, editor.reload);
  const [sel, setSel] = useState<string | null>(null);
  // A link such as /map?select=loki (the unreachable-logs banner) opens that component's settings.
  const [params] = useSearchParams();
  const wanted = params.get("select");
  const opened = useRef("");
  useEffect(() => {
    const target = wanted ? live.data?.components.find((c) => c.type === wanted) : undefined;
    if (!target || opened.current === `${env.key}:${wanted}`) return;
    opened.current = `${env.key}:${wanted}`;
    setSel(target.id);
  }, [wanted, live.data, env.key]);
  const allowHttp = async (host: string) => {
    const reason = await ask({
      title: `Allow plain http to ${host}?`,
      body: "What passes over plain http can be read or changed on the way. Use it for a Loki or model server on a network you trust, until it has TLS. It's listed under Governance, where it can be removed.",
      reason: "Reason",
      ok: "Allow",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => allowHttpHost(host, reason));
      toast(`Plain http to ${host} allowed.`, "ok");
      await editor.reload();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: httpHostsKey });
    }
  };
  const [linkSel, setLinkSel] = useState<string | null>(null);
  // The list of what stops the draft saving, opened from the bar.
  const [showBlockers, setShowBlockers] = useState(false);
  // Other environments' saved maps, to copy from.
  const others = useQueries({
    queries: product.environments
      .filter((e) => e.key !== env.key)
      .map((e) => ({ queryKey: ["maps", product.key, e.key], queryFn: () => fetchMap(product.key, e.key), enabled: !!editor.doc })),
  });

  // A different environment is a different map: leave the editor.
  useEffect(() => {
    editor.close();
    setSel(null);
    setLinkSel(null);
  }, [product.key, env.key]);

  const types = useMemo(() => Object.fromEntries((typesQ.data?.types ?? []).map((t) => [t.key, t])), [typesQ.data]);
  if (live.isError) return <Failed what="the map" error={live.error} />;
  if (typesQ.isError) return <Failed what="the component types" error={typesQ.error} />;
  if (!live.data || !typesQ.data) return <Loading what="the map" />;
  const map = live.data;
  const edit = !!editor.doc && !!editor.draft;
  const doc: MapDocument = editor.doc ?? { components: map.components, links: map.links };
  const draftById = Object.fromEntries((editor.draft?.components ?? []).map((c) => [c.id, c]));
  const isEmpty = doc.components.length <= 1;
  const status: Record<string, Shown> = edit ? {} : Object.fromEntries(map.components.map((c) => [c.id, shownOf(c.status)]));
  const attention = new Set(Object.values(draftById).filter((c) => c.check.blockers.length).map((c) => c.id));
  const nextVersion = (map.version ?? 0) + 1;
  const copyable = others.map((q) => q.data).filter((m): m is MapRead => !!m?.version);

  const commit = (next: MapDocument) => editor.commit(next);
  const update = (id: string, change: Partial<Component>) =>
    commit({ ...doc, components: doc.components.map((c) => (c.id === id ? { ...c, ...change } : c)) });
  const setValue = (c: Component, key: string, value: unknown) => update(c.id, { values: { ...c.values, [key]: value } });

  const startEditing = async () => {
    try {
      await editor.open(!!map.draft);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };
  const add = (type: string, x: number, y: number, values: Record<string, unknown> = {}, name?: string): Component => {
    const t = types[type];
    const defaults = Object.fromEntries((t?.fields ?? []).filter((f) => f.default !== null && f.kind !== "secret").map((f) => [f.key, f.default]));
    return { id: newId("c"), type, name: name ?? t?.name ?? type, x: Math.round(x), y: Math.round(y), values: { ...defaults, ...values } };
  };
  const addOne = (type: string, x: number, y: number) => {
    if (types[type]?.singleton && doc.components.some((c) => c.type === type)) {
      toast(`A map has at most one ${types[type]?.name}.`, "warn");
      return;
    }
    const c = add(type, x, y);
    commit({ ...doc, components: [...doc.components, c] });
    setSel(c.id);
    setLinkSel(null);
  };
  const connect = (a: string, b: string) => {
    if (doc.links.some((l) => (l.a === a && l.b === b) || (l.a === b && l.b === a))) return;
    const link = { id: newId("l"), a, b, label: "connects to" };
    commit({ ...doc, links: [...doc.links, link] });
    setLinkSel(link.id);
    setSel(null);
  };
  // Turns a connection round: what it starts at becomes what it ends at.
  const swap = (id: string) => commit({ ...doc, links: doc.links.map((l) => (l.id === id ? { ...l, a: l.b, b: l.a } : l)) });
  const shape = (kind: "split" | "one" | "copy", from?: MapRead) => {
    const aegis = doc.components.find((c) => c.type === "aegis");
    if (!aegis) return;
    if (kind === "copy" && from) {
      const ids: Record<string, string> = { [from.components.find((c) => c.type === "aegis")?.id ?? "aegis"]: aegis.id };
      const copied = from.components.filter((c) => c.type !== "aegis").map((c) => {
        const id = newId("c");
        ids[c.id] = id;
        return { id, type: c.type, name: c.name, x: c.x, y: c.y, values: { ...c.values } };
      });
      const links = from.links.filter((l) => ids[l.a] && ids[l.b]).map((l) => ({ id: newId("l"), a: ids[l.a]!, b: ids[l.b]!, label: l.label }));
      commit({ components: [aegis, ...copied], links });
      toast(`Copied ${copied.length} components from ${from.environment}: settings kept, secrets and tests not.`, "info");
      return;
    }
    const parts: Component[] = [];
    const links: { a: string; b: string; label: string }[] = [];
    let core: Component;
    if (kind === "split") {
      const web = add("frontend", 200, 200, {}, "Frontend");
      core = add("backend", 420, 200, {}, "Backend");
      const db = add("database", 420, 480, {}, "Database");
      parts.push(web, core, db);
      links.push({ a: web.id, b: core.id, label: "Calls the API" }, { a: core.id, b: db.id, label: "Reads and writes" });
    } else {
      core = add("app", 380, 330, { covers: "Frontend, backend and database" }, "Application");
      parts.push(core);
    }
    const loki = doc.components.find((c) => c.type === "loki") ?? add("loki", 1100, 140);
    const act = doc.components.find((c) => c.type === "actions") ?? add("actions", 1100, 540);
    if (!doc.components.includes(loki)) parts.push(loki);
    if (!doc.components.includes(act)) parts.push(act);
    links.push({ a: core.id, b: loki.id, label: "Ships logs" }, { a: aegis.id, b: loki.id, label: "Reads the logs" }, { a: aegis.id, b: act.id, label: "Sends approved fixes" }, { a: act.id, b: core.id, label: "Runs the action" });
    commit({ components: [...doc.components, ...parts], links: [...doc.links, ...links.map((l) => ({ id: newId("l"), ...l }))] });
    setSel(core.id);
    toast("Shape added. Fill in each box (yellow ones need settings), test the connections, then save.", "info");
  };
  const place = async (name: string, boxId: string) => {
    if (!edit) await startEditing();
    // The draft starts from the saved map, so the box is there under the same id.
    const source = editor.doc ?? { components: map.components, links: map.links };
    const box = source.components.find((c) => c.id === boxId);
    if (!box) return;
    editor.commit({ ...source, components: source.components.map((c) => (c.id === boxId ? { ...c, values: { ...c.values, components: [...listOf(c.values.components), name] } } : c)) });
    setSel(boxId);
    toast(`${name} placed on ${box.name} in the draft. Test it and save.`, "info");
  };
  const save = async () => {
    const changes = editor.draft?.changes ?? [];
    const reason = await ask({
      title: `Save ${env.key}'s map as version ${nextVersion}?`,
      body: `${changes.slice(0, 8).join("; ")}${changes.length > 8 ? "; …" : ""}. The signals service, executor and probes pick it up within seconds.`,
      reason: "Reason",
      ok: `Save as v${nextVersion}`,
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => editor.save(reason));
      toast(`Saved as version ${nextVersion}.`, "ok");
      setSel(null);
      void queries.invalidateQueries({ queryKey: ["maps", product.key, env.key] });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };
  const discard = async () => {
    const changes = editor.draft?.changes.length ?? 0;
    if (changes) {
      const ok = await ask({ title: "Discard the draft?", body: `${changes} change(s) are lost. The saved map stays as it is.`, ok: "Discard", tone: "bad" });
      if (ok === null) return;
    }
    try {
      await editor.discard();
      setSel(null);
      void queries.invalidateQueries({ queryKey: ["maps", product.key, env.key] });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };

  const blockers = editor.draft?.blockers ?? [];
  const changes = editor.draft?.changes ?? [];
  const palette = (
    <aside className="palette panel">
      <div className="panel__head">
        <h2 style={{ fontSize: 14 }}>Components</h2>
      </div>
      {GROUPS.map(([groups, title]) => (
        <div key={title}>
          <div className="eyebrow" style={{ marginTop: 6 }}>
            {title}
          </div>
          {typesQ.data.types
            .filter((t) => groups.includes(t.group) || (title === "What Aegis needs" && t.key === "kb"))
            .map((t) => (
              <div
                key={t.key}
                className="pal-item"
                draggable
                onDragStart={(e) => e.dataTransfer.setData("text/plain", t.key)}
                onClick={() => addOne(t.key, 160 + ((doc.components.length * 97) % 960), 120 + ((doc.components.length * 61) % 460))}
                title={t.description}
              >
                <b>{t.name}</b>
                <span className="hint">{t.description}</span>
              </div>
            ))}
        </div>
      ))}
    </aside>
  );

  return (
    <>
      <div className="page-head">
        <h1>System Map</h1>
        <span className="mono small muted">{env.key}</span>
        <span className="spacer" />
        {!edit && (
          <>
            <span className="row small muted">
              {map.version ? `Version ${map.version} · saved ${rel(map.saved_at ?? "")} by ${map.saved_by ?? ""}` : "Not built yet"}
              {map.draft && ` · a draft by ${map.draft.updated_by} is open`}
            </span>
            <button
              className={`btn ${isEmpty ? "btn--primary" : ""}`}
              onClick={() => void startEditing()}
              disabled={!can.admin}
              title={can.admin ? undefined : "Only Admins build and change the map"}
            >
              <Icon name="sliders" /> {map.draft ? "Continue the draft" : isEmpty ? "Build this map" : "Edit map"}
            </button>
          </>
        )}
      </div>
      <p className="lede">
        {edit
          ? `Editing ${env.key}'s map. Changes are a draft until you save; every connection you add or change must pass its test first.`
          : `How ${product.name}'s systems connect in ${env.key}, and which ones Aegis sees trouble in. Each environment has its own map, built by an Admin.`}
      </p>
      {!edit && <LogsNotReadBanner product={product.key} productName={product.name} env={env.key} />}
      {edit && editor.draft && (
        <>
          {editor.draft.stale && (
            <div className="banner banner--warn" style={{ marginBottom: 12 }}>
              <Icon name="alert" size={18} />
              <div className="banner__body">Someone saved this map after this draft began, so it can't be saved. Discard it and start again.</div>
            </div>
          )}
          <div className="editbar">
            <b>Draft</b>
            <span className="mono small">
              v{editor.draft.base_version} → v{nextVersion}
            </span>
            <Chip tone={changes.length ? "warn" : "neutral"}>
              {changes.length} change{changes.length === 1 ? "" : "s"}
            </Chip>
            <label className="row small">
              Copy from{" "}
              <select
                className="ctl"
                value=""
                onChange={(e) => {
                  const from = copyable.find((m) => m.environment === e.target.value);
                  if (from) shape("copy", from);
                }}
              >
                <option value="">another environment…</option>
                {copyable.map((m) => (
                  <option key={m.environment}>{m.environment}</option>
                ))}
              </select>
            </label>
            <span className="spacer" />
            {editor.busy && <span className="small muted">Saving the draft…</span>}
            {blockers.length > 0 && (
              <button
                className="btn btn--sm btn--ghost"
                style={{ color: "var(--warn-text)" }}
                aria-expanded={showBlockers}
                onClick={() => setShowBlockers((x) => !x)}
              >
                <Icon name="alert" size={14} /> {blockers.length} to fix before saving
              </button>
            )}
            <button className="btn btn--sm" onClick={() => void discard()}>
              Discard
            </button>
            <button className="btn btn--sm btn--primary" onClick={() => void save()} disabled={blockers.length > 0 || !changes.length || editor.draft.stale || editor.busy}>
              <Icon name="check" /> Save as v{nextVersion}
            </button>
          </div>
          {showBlockers && blockers.length > 0 && (
            <div className="banner banner--warn" style={{ marginBottom: 12 }}>
              <Icon name="alert" size={18} />
              <div className="banner__body">
                <b>To fix before saving</b>
                <ul className="bul small" style={{ marginTop: 4 }}>
                  {blockers.map((b) => (
                    <li key={b}>{b}</li>
                  ))}
                </ul>
              </div>
            </div>
          )}
        </>
      )}
      <div className={`map-wrap ${edit ? "map-wrap--edit" : ""}`}>
        {edit && palette}
        <div className="map-canvas">
          <Canvas
            components={doc.components}
            links={doc.links}
            types={types}
            status={status}
            edit={edit}
            selected={sel}
            selectedLink={linkSel}
            attention={attention}
            onSelect={(id) => {
              setSel(id);
              setLinkSel(null);
            }}
            onSelectLink={(id) => {
              setLinkSel(id);
              setSel(null);
            }}
            onMove={(id, x, y) => update(id, { x, y })}
            onConnect={connect}
            onDrop={addOne}
            emptyText={isEmpty ? (edit ? "Drag components here from the palette" : "This environment's map is empty. An Admin builds it by dragging components onto it.") : undefined}
          />
        </div>
        <section className="panel inspector">
          {edit ? (
            <EditInspector
              doc={doc}
              draft={draftById}
              types={types}
              sel={sel}
              linkSel={linkSel}
              readiness={editor.draft?.readiness ?? []}
              unplaced={map.unmapped_log_components.filter((n) => !doc.components.some((c) => listOf(c.values.components).includes(n)))}
              empty={isEmpty}
              copyable={copyable}
              onClose={() => {
                setSel(null);
                setLinkSel(null);
              }}
              onRename={(id, name) => update(id, { name })}
              onValue={setValue}
              onSecret={(c, f, v) => void editor.secret(c, f, v)}
              onTest={(id) => editor.test(id)}
              onRemove={async (c) => {
                const n = doc.links.filter((l) => l.a === c.id || l.b === c.id).length;
                const ok = await ask({ title: `Remove ${c.name} from the map?`, body: `Its settings and secrets, and its ${n} connection(s), go when you save.`, ok: "Remove", tone: "bad" });
                if (ok === null) return;
                commit({ components: doc.components.filter((x) => x.id !== c.id), links: doc.links.filter((l) => l.a !== c.id && l.b !== c.id) });
                setSel(null);
              }}
              onLinkLabel={(id, label) => commit({ ...doc, links: doc.links.map((l) => (l.id === id ? { ...l, label } : l)) })}
              onConnect={connect}
              onLinkSwap={swap}
              onLinkRemove={(id) => {
                commit({ ...doc, links: doc.links.filter((l) => l.id !== id) });
                setLinkSel(null);
              }}
              onShape={shape}
              onPlace={(n, b) => void place(n, b)}
              onAllowHttp={can.admin ? allowHttp : undefined}
            />
          ) : (
            <LiveInspector map={map} types={types} sel={sel} onSelect={setSel} incidents={incidents.data ?? []} canPlace={can.admin} onPlace={(n, b) => void place(n, b)} />
          )}
        </section>
      </div>
    </>
  );
}

function Readiness({ readiness }: { readiness: { need: string; label: string; without: string; given_by: string[] }[] }) {
  return (
    <>
      <h3>What Aegis needs here</h3>
      <ul className="bul small" style={{ listStyle: "none", padding: 0 }}>
        {readiness.map((r) => (
          <li key={r.need} className="row" style={{ flexWrap: "nowrap", alignItems: "flex-start" }}>
            {r.given_by.length ? (
              <Chip tone="ok" icon={false}>
                <Icon name="check" size={12} />
              </Chip>
            ) : (
              <Chip tone={r.need === "notify" ? "neutral" : "warn"}>–</Chip>
            )}
            <span>
              <b>{r.label}</b>
              <br />
              <span className="hint">{r.given_by.length ? r.given_by.join(", ") : r.without}</span>
            </span>
          </li>
        ))}
      </ul>
    </>
  );
}

function Unplaced({ names, boxes, edit, canPlace, onPlace }: { names: string[]; boxes: Component[]; edit: boolean; canPlace: boolean; onPlace: (name: string, box: string) => void }) {
  if (!names.length) return null;
  return (
    <>
      <h3>
        Logs no box lists <Chip tone="warn">{names.length}</Chip>
      </h3>
      <p className="hint">
        Aegis reads these lines but can't place them, so they colour no box. {edit ? "" : canPlace ? "Placing one starts a draft." : "An Admin places them."}
      </p>
      {names.map((name) => (
        <div key={name} className="row" style={{ flexWrap: "nowrap", margin: "4px 0" }}>
          <span className="mono small" style={{ flex: 1 }}>
            {name}
          </span>
          {canPlace && boxes.length > 0 && (
            <select className="ctl" style={{ maxWidth: 160 }} value="" onChange={(e) => e.target.value && onPlace(name, e.target.value)}>
              <option value="">Add to a box…</option>
              {boxes.map((b) => (
                <option key={b.id} value={b.id}>
                  {b.name}
                </option>
              ))}
            </select>
          )}
        </div>
      ))}
      <div className="sep" />
    </>
  );
}

function LiveInspector({
  map,
  types,
  sel,
  onSelect,
  incidents,
  canPlace,
  onPlace,
}: {
  map: MapRead;
  types: Record<string, ComponentType>;
  sel: string | null;
  onSelect: (id: string | null) => void;
  incidents: { id: string; priority: string; title: string }[];
  canPlace: boolean;
  onPlace: (name: string, box: string) => void;
}) {
  const n = map.components.find((c) => c.id === sel);
  const boxes = map.components.filter((c) => types[c.type]?.group === "monitored");
  if (!n) {
    const attention = map.components.filter((c) => c.status === "degraded" || c.status === "down");
    return (
      <>
        <div className="panel__head">
          <h2>Needs attention</h2>
          <Chip tone={attention.length ? "warn" : "ok"}>{attention.length}</Chip>
        </div>
        {attention.length ? (
          attention.map((x) => (
            <button key={x.id} className="menu__item" onClick={() => onSelect(x.id)}>
              <span className="dot" style={{ background: MAP_STATE[shownOf(x.status)][1] }} />
              {x.name}
              <span className="spacer" />
              <span className="hint">{MAP_STATE[shownOf(x.status)][0]}</span>
            </button>
          ))
        ) : (
          <p className="hint">Nothing on this map needs attention.</p>
        )}
        <div className="sep" />
        <Unplaced names={map.unmapped_log_components} boxes={boxes} edit={false} canPlace={canPlace} onPlace={onPlace} />
        <Readiness readiness={map.readiness} />
        <div className="sep" />
        <div className="row small">
          {Object.values(MAP_STATE).map(([l, c]) => (
            <span key={l} className="row" style={{ gap: 5 }}>
              <span className="dot" style={{ background: c }} />
              {l}
            </span>
          ))}
        </div>
        <p className="hint">Grey means Aegis has no signal for it, never "healthy".</p>
      </>
    );
  }
  const t = types[n.type];
  const st = shownOf(n.status);
  const conns = map.links.filter((l) => l.a === n.id || l.b === n.id);
  const name = (id: string) => map.components.find((c) => c.id === id)?.name;
  const related = incidents.filter((i) => n.incident_ids.includes(i.id));
  return (
    <>
      <div className="panel__head">
        <h2>{n.name}</h2>
        <Chip tone={({ ok: "ok", warn: "warn", bad: "bad", unknown: "neutral" } as const)[st]}>{MAP_STATE[st][0]}</Chip>
        <span className="spacer" />
        <button className="btn btn--ghost btn--sm" onClick={() => onSelect(null)} aria-label="Close">
          <Icon name="x" />
        </button>
      </div>
      <p className="small">
        <Chip>{t?.name ?? n.type}</Chip> {t?.description}
      </p>
      {n.reasons.map((r) => (
        <p key={r} className="hint">
          {r}
        </p>
      ))}
      {typeof n.values.owner === "string" && n.values.owner ? (
        <p className="small">
          Owner: <b>{n.values.owner}</b> · {String(n.values.owner_contact ?? "")}
        </p>
      ) : (
        t?.group === "monitored" && <p className="hint">No owner set: its incidents go to the default owner.</p>
      )}
      <h3>Connections</h3>
      {conns.length ? (
        <ul className="bul small">
          {conns.map((l) => (
            <li key={l.id}>
              {name(l.a === n.id ? l.b : l.a)}: {l.label}
            </li>
          ))}
        </ul>
      ) : (
        <p className="hint">None.</p>
      )}
      {t?.group === "monitored" && (
        <>
          <h3>Open incidents here</h3>
          {related.length ? (
            related.map((i) => (
              <Link key={i.id} className="small" to={`/incident/${i.id}`}>
                <Prio p={i.priority} /> {incidentTitle(i)}
              </Link>
            ))
          ) : (
            <p className="hint">None.</p>
          )}
        </>
      )}
    </>
  );
}

interface EditProps {
  doc: MapDocument;
  draft: Record<string, DraftComponent>;
  types: Record<string, ComponentType>;
  sel: string | null;
  linkSel: string | null;
  readiness: { need: string; label: string; without: string; given_by: string[] }[];
  unplaced: string[];
  empty: boolean;
  copyable: MapRead[];
  onClose: () => void;
  onRename: (id: string, name: string) => void;
  onValue: (c: Component, key: string, value: unknown) => void;
  onSecret: (component: string, field: string, value: string | null) => void;
  onTest: (id: string) => Promise<unknown>;
  onRemove: (c: Component) => void;
  onLinkLabel: (id: string, label: string) => void;
  /** Connects the first box to the second (from, to). */
  onConnect: (a: string, b: string) => void;
  onLinkSwap: (id: string) => void;
  onLinkRemove: (id: string) => void;
  onShape: (kind: "split" | "one" | "copy", from?: MapRead) => void;
  onPlace: (name: string, box: string) => void;
  /** Allows plain http to a host (Admins), from the blocker that asks for it. */
  onAllowHttp?: (host: string) => Promise<void>;
}

function EditInspector(p: EditProps) {
  const [testing, setTesting] = useState<string | null>(null);
  const n = p.doc.components.find((c) => c.id === p.sel);
  const link = p.doc.links.find((l) => l.id === p.linkSel);
  const name = (id: string) => p.doc.components.find((c) => c.id === id)?.name;
  if (link)
    return (
      <>
        <div className="panel__head">
          <h2>Connection</h2>
        </div>
        <div className="link-dir">
          <div>
            <span className="eyebrow">From</span>
            <b>{name(link.a)}</b>
          </div>
          <span className="link-dir__arrow" aria-hidden="true">
            →
          </span>
          <div>
            <span className="eyebrow">To</span>
            <b>{name(link.b)}</b>
          </div>
        </div>
        <p className="hint">The arrow on the map points from the first box to the second.</p>
        <div className="row">
          <button className="btn btn--sm" onClick={() => p.onLinkSwap(link.id)}>
            <Icon name="refresh" /> Swap direction
          </button>
        </div>
        <label className="field">
          What flows over it
          <input key={link.id} className="ctl" defaultValue={link.label} onBlur={(e) => e.target.value.trim() && e.target.value.trim() !== link.label && p.onLinkLabel(link.id, e.target.value.trim())} />
        </label>
        <div className="row">
          <button className="btn btn--sm btn--bad" onClick={() => p.onLinkRemove(link.id)}>
            <Icon name="x" /> Remove connection
          </button>
        </div>
      </>
    );
  if (!n)
    return (
      <>
        <div className="panel__head">
          <h2>Build the map</h2>
        </div>
        <ol className="ord small">
          <li>
            <span>Drag a component from the palette onto the map (or click it).</span>
          </li>
          <li>
            <span>Fill in its settings; secrets are never shown again.</span>
          </li>
          <li>
            <span>Drag from its green handle to another component (it lights up when you can let go), or click the handle and then the component. Or pick the two below.</span>
          </li>
          <li>
            <span>Test each connection, then save.</span>
          </li>
        </ol>
        <ConnectForm components={p.doc.components} links={p.doc.links} onConnect={p.onConnect} />
        <div className="sep" />
        {p.empty && (
          <>
            <h3>Start from a shape</h3>
            <div className="stack" style={{ gap: 6 }}>
              <button className="pal-item" onClick={() => p.onShape("split")}>
                <b>Frontend + Backend + Database</b>
                <span className="hint">Three boxes, with Loki and an Action endpoint to fill in</span>
              </button>
              <button className="pal-item" onClick={() => p.onShape("one")}>
                <b>One Application service</b>
                <span className="hint">The whole product in one box, covering frontend, backend and database</span>
              </button>
              {p.copyable[0] && (
                <button className="pal-item" onClick={() => p.onShape("copy", p.copyable[0])}>
                  <b>Copy from {p.copyable[0].environment}</b>
                  <span className="hint">Its boxes and settings; secrets and tests aren't copied</span>
                </button>
              )}
            </div>
            <p className="hint">Or drag components from the palette. Ask Aegis can help you draw it.</p>
            <div className="sep" />
          </>
        )}
        <Unplaced names={p.unplaced} boxes={p.doc.components.filter((c) => p.types[c.type]?.group === "monitored")} edit canPlace onPlace={p.onPlace} />
        <Readiness readiness={p.readiness} />
      </>
    );

  const t = p.types[n.type];
  const d = p.draft[n.id];
  const conns = p.doc.links.filter((l) => l.a === n.id || l.b === n.id);
  const test = d?.test;
  const runTest = async () => {
    setTesting(n.id);
    try {
      await p.onTest(n.id);
    } finally {
      setTesting(null);
    }
  };
  return (
    <>
      <div className="panel__head">
        <h2 style={{ fontSize: 15 }}>{t?.name ?? n.type}</h2>
        <span className="spacer" />
        <button className="btn btn--ghost btn--sm" onClick={p.onClose} aria-label="Close">
          <Icon name="x" />
        </button>
      </div>
      <p className="hint">{t?.description}</p>
      <label className="field">
        Name *
        <input key={`${n.id}-name`} className="ctl" defaultValue={n.name} onBlur={(e) => e.target.value.trim() && e.target.value.trim() !== n.name && p.onRename(n.id, e.target.value.trim())} />
      </label>
      {d && d.check.blockers.length > 0 && (
        <ul className="bul small" style={{ color: "var(--warn-text)" }}>
          {d.check.blockers.map((b) => {
            const host = hostToAllow(b);
            return (
              <li key={b}>
                {b}
                {host && p.onAllowHttp && (
                  <>
                    {" "}
                    <button className="btn btn--sm" style={{ marginTop: 4 }} onClick={() => void p.onAllowHttp?.(host)}>
                      Allow plain http to {host}…
                    </button>
                  </>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {SECTIONS.map(([sec, title]) => {
        const fields = (t?.fields ?? []).filter((f) => (SECTION_OF[f.key] ?? "connection") === sec && shown(n.values, f));
        const testRow =
          sec === "connection" && t?.testable ? (
            <div className="row">
              <button className={`btn btn--sm ${d?.check.test_needed && !test?.counts ? "btn--primary" : ""}`} onClick={() => void runTest()} disabled={testing === n.id}>
                {testing === n.id ? (
                  "Testing…"
                ) : (
                  <>
                    <Icon name="refresh" /> Test connection
                  </>
                )}
              </button>
              {test ? (
                <span className="small test-result" style={{ color: `var(--${test.ok ? "ok-text" : "bad-text"})` }}>
                  <Icon name={test.ok ? "check" : "x"} size={12} /> {test.detail}
                  {!test.counts && " (changed since: test again)"}
                </span>
              ) : (
                d?.check.test_needed && <span className="hint">Needed before saving</span>
              )}
            </div>
          ) : null;
        if (!fields.length && !testRow) return null;
        const hint =
          sec === "watch"
            ? "Lines under these log names, incidents on these rules, and the probe decide this box's status."
            : sec === "owner"
              ? n.type === "aegis"
                ? "Gets incidents on no box, or on a box without its own owner."
                : "Gets incidents on this box that no known fault explains. Both or neither."
              : null;
        return (
          <div key={sec} className="insp-sec">
            <div className="eyebrow">{title}</div>
            {hint && <p className="hint">{hint}</p>}
            {fields.map((f) => (
              <Field key={`${n.id}-${f.key}`} c={n} f={f} secret={d?.secrets[f.key]} onValue={p.onValue} onSecret={p.onSecret} />
            ))}
            {testRow}
            {sec === "connection" && <DbGrantHelp type={n.type} engine={n.values.engine} />}
          </div>
        );
      })}
      <h3>Connections</h3>
      {conns.length ? (
        <ul className="bul small">
          {conns.map((l) => (
            <li key={l.id}>
              {l.a === n.id ? "→" : "←"} {name(l.a === n.id ? l.b : l.a)}: {l.label}
            </li>
          ))}
        </ul>
      ) : (
        <p className="hint">None yet: drag from its green handle to another component, or pick one here.</p>
      )}
      <ConnectForm components={p.doc.components} links={p.doc.links} from={n.id} onConnect={p.onConnect} />
      {n.type !== "aegis" && (
        <div className="row">
          <button className="btn btn--sm btn--bad" onClick={() => p.onRemove(n)}>
            <Icon name="x" /> Remove from the map
          </button>
        </div>
      )}
    </>
  );
}

/** Connects two boxes without dragging: pick where the connection starts and where it ends. */
function ConnectForm({ components, links, from, onConnect }: { components: Component[]; links: { a: string; b: string }[]; from?: string; onConnect: (a: string, b: string) => void }) {
  const [a, setA] = useState(from ?? "");
  const [b, setB] = useState("");
  useEffect(() => {
    setA(from ?? "");
    setB("");
  }, [from]);
  const joined = (x: string, y: string) => links.some((l) => (l.a === x && l.b === y) || (l.a === y && l.b === x));
  if (components.length < 2) return null;
  const ok = !!a && !!b && a !== b && !joined(a, b);
  const options = (skip: string, other: string) =>
    components.filter((c) => c.id !== skip).map((c) => (
      <option key={c.id} value={c.id} disabled={!!other && joined(other, c.id)}>
        {c.name}
        {other && joined(other, c.id) ? " (already connected)" : ""}
      </option>
    ));
  return (
    <div className="connect-form">
      <div className="eyebrow">Connect two components</div>
      <label className="field">
        From
        <select className="ctl" style={{ width: "100%" }} value={a} disabled={!!from} onChange={(e) => setA(e.target.value)}>
          <option value="">Choose…</option>
          {components.map((c) => (
            <option key={c.id} value={c.id}>
              {c.name}
            </option>
          ))}
        </select>
      </label>
      <label className="field">
        To
        <select className="ctl" style={{ width: "100%" }} value={b} onChange={(e) => setB(e.target.value)}>
          <option value="">Choose…</option>
          {options(a, a)}
        </select>
      </label>
      <div className="row">
        <button
          className="btn btn--sm"
          disabled={!ok}
          onClick={() => {
            onConnect(a, b);
            setB("");
          }}
        >
          Connect
        </button>
      </div>
    </div>
  );
}

function Field({
  c,
  f,
  secret,
  onValue,
  onSecret,
}: {
  c: Component;
  f: FieldSpec;
  secret?: { set: boolean; hint: string; pending: boolean };
  onValue: (c: Component, key: string, value: unknown) => void;
  onSecret: (component: string, field: string, value: string | null) => void;
}) {
  const label = `${f.label}${f.required ? " *" : ""}`;
  const v = c.values[f.key];
  if (f.kind === "secret")
    return (
      <label className="field">
        {label}
        {secret?.set && (
          <span className="row">
            <span className="chip chip--ok">
              <Icon name="lock" size={12} /> set{secret.hint ? `, ends ${secret.hint}` : ""}
              {secret.pending ? " (not saved yet)" : ""}
            </span>
            <button className="btn btn--ghost btn--sm" onClick={(e) => (e.preventDefault(), onSecret(c.id, f.key, null))}>
              Clear
            </button>
          </span>
        )}
        <input
          className="ctl"
          type="password"
          autoComplete="off"
          placeholder={secret?.set ? "Replace…" : "Never shown again once saved"}
          onBlur={(e) => {
            if (e.target.value) {
              onSecret(c.id, f.key, e.target.value);
              e.target.value = "";
            }
          }}
        />
      </label>
    );
  if (f.kind === "select")
    return (
      <label className="field">
        {label}
        <select className="ctl" style={{ width: "100%" }} value={String(v ?? "")} onChange={(e) => onValue(c, f.key, e.target.value)}>
          <option value="">Choose…</option>
          {f.options.map((o) => (
            <option key={o}>{o}</option>
          ))}
        </select>
      </label>
    );
  if (f.kind === "toggle")
    return (
      <label className="row small" style={{ flexWrap: "nowrap" }}>
        <input type="checkbox" checked={!!v} onChange={(e) => onValue(c, f.key, e.target.checked)} /> {f.label}
      </label>
    );
  const text = f.kind === "list" ? listOf(v).join(", ") : String(v ?? "");
  return (
    <label className="field">
      {label}
      <input
        key={`${c.id}-${f.key}-${text}`}
        className="ctl"
        type={f.kind === "number" ? "number" : "text"}
        defaultValue={text}
        min={f.minimum ?? undefined}
        placeholder={f.placeholder ?? ""}
        onBlur={(e) => {
          const raw = e.target.value;
          if (raw === text) return;
          onValue(c, f.key, f.kind === "list" ? listOf(raw) : f.kind === "number" ? (raw === "" ? "" : Number(raw)) : raw);
        }}
      />
    </label>
  );
}
