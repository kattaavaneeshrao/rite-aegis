/* Applications & Environments (the prototype's appsPage): what Aegis monitors, and how far each environment is set
   up. An Admin registers applications and adds their environments here, and edits or deletes them. A delete asks for
   the key to be typed back: one that had incidents is kept as history (hidden, its incidents kept), one that had none
   is removed for real. */

import { useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { post } from "../api/client";
import { deleteEnvironment, deleteProduct, deletedText, renameEnvironment, updateProduct } from "../api/registry";
import { fetchMap, fetchTypes } from "../api/maps";
import { keys } from "../api/queries";
import type { Environment, Product } from "../api/types";
import { setupOf, typeIndex } from "../apps/setup";
import { useScope } from "../console";
import { useSession } from "../session";
import { Chip, Icon, ModeChip } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

export function Apps() {
  const { products } = useScope();
  // A link such as /apps#app-RITESYNC (the Add an app checklist) scrolls to that application.
  const { hash } = useLocation();
  useEffect(() => {
    if (hash) document.getElementById(decodeURIComponent(hash.slice(1)))?.scrollIntoView?.({ block: "start" });
  }, [hash, products.length]);
  return (
    <>
      <div className="page-head">
        <h1>Applications &amp; Environments</h1>
      </div>
      <p className="lede">
        The applications Aegis monitors, and how far each environment is set up. Open an environment to finish its setup: its
        map and its mode.
      </p>
      <div className="stack">
        {products.map((p) => (
          <ProductPanel key={p.key} p={p} />
        ))}
      </div>
      <Register />
    </>
  );
}

/** Registering another application (POST /api/v1/products, Admins with a recent sign-in). */
function Register() {
  const { can, withFreshSignIn } = useSession();
  const { goTo } = useScope();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [key, setKey] = useState("");
  const [name, setName] = useState("");
  const register = async () => {
    const k = key.trim().toUpperCase();
    const reason = await ask({
      title: `Monitor ${name.trim()} (${k})?`,
      body: "Aegis creates the application with an empty action allow-list. Nothing is proposed to run for it until its actions are allowed.",
      reason: "Reason",
      ok: "Register",
    });
    if (reason === null) return;
    try {
      const added = await withFreshSignIn(() => post<Product>("/api/v1/products", { key: k, name: name.trim(), reason }));
      setKey("");
      setName("");
      await queries.invalidateQueries({ queryKey: keys.products });
      goTo(added.key, "");
      toast(`${added.name} registered. Next: import its pack file under Catalog, add its environments, draw their maps and allow its actions under Governance.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };
  return (
    <section className="panel" style={{ marginTop: 16 }}>
      <div className="panel__head">
        <h2>Monitor another application</h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      <p className="small">
        Registering creates the application with an empty action allow-list. Then import its pack file under Catalog (its rules and
        actions), add its environments here, draw each environment's map, and allow its actions under Governance.
      </p>
      {can.admin ? (
        <div className="row">
          <input
            className="ctl mono"
            placeholder="Key, e.g. OTHERAPP"
            style={{ maxWidth: 200 }}
            value={key}
            maxLength={32}
            onChange={(e) => setKey(e.target.value.toUpperCase().replace(/[^A-Z0-9_]/g, ""))}
          />
          <input className="ctl" placeholder="Name, e.g. Other App" style={{ maxWidth: 260 }} value={name} maxLength={128} onChange={(e) => setName(e.target.value)} />
          <button className="btn btn--sm btn--primary" onClick={() => void register()} disabled={key.trim().length < 2 || !name.trim()}>
            Register
          </button>
        </div>
      ) : (
        <p className="hint">Only an Admin registers an application.</p>
      )}
      <p className="hint" style={{ marginTop: 8 }}>
        Runbook: <span className="mono">docs/runbooks/adding-an-application.md</span>.
      </p>
    </section>
  );
}

/** What an Admin edits about an application: its name and key, read once the dialog closes. */
function EditFields({ holder }: { holder: { name: string; key: string } }) {
  const [name, setName] = useState(holder.name);
  const [key, setKey] = useState(holder.key);
  return (
    <>
      <label className="field">
        Name
        <input
          className="ctl"
          value={name}
          maxLength={128}
          onChange={(e) => {
            setName(e.target.value);
            holder.name = e.target.value;
          }}
        />
      </label>
      <label className="field">
        Key
        <input
          className="ctl mono"
          value={key}
          maxLength={32}
          onChange={(e) => {
            const value = e.target.value.toUpperCase().replace(/[^A-Z0-9_]/g, "");
            setKey(value);
            holder.key = value;
          }}
        />
        <span className="field__hint">
          A new key moves every incident, signal and setting that names it. It is refused while incidents, approvals or
          code fixes are open for the application.
        </span>
      </label>
    </>
  );
}

/** The warning every delete shows: what is removed, what is kept, and that it cannot be undone here. */
function DeleteWarning({ what, keyName, removed }: { what: string; keyName: string; removed: string }) {
  return (
    <div className="banner banner--bad" role="alert" style={{ margin: "8px 0" }}>
      <Icon name="alert" size={18} />
      <div className="banner__body">
        <b>This cannot be undone from the console.</b>
        <ul style={{ margin: "6px 0 0", paddingLeft: 18 }}>
          <li>
            If {keyName} has had incidents, the {what} is kept as history: hidden everywhere, its incidents stay in the
            database, and its key cannot be used again.
          </li>
          <li>If it has had none, it is removed for real, with {removed}.</li>
          <li>Aegis stops reading its logs, and its running workflows are stopped.</li>
        </ul>
      </div>
    </div>
  );
}

function ProductPanel({ p }: { p: Product }) {
  const { can, withFreshSignIn } = useSession();
  const { product, env, goTo } = useScope();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [name, setName] = useState("");
  const edit = async () => {
    const holder = { name: p.name, key: p.key };
    const reason = await ask({ title: `Edit ${p.name}`, content: <EditFields holder={holder} />, reason: "Reason", ok: "Save" });
    if (reason === null) return;
    const newName = holder.name.trim();
    const newKey = holder.key.trim();
    const body: { name?: string; key?: string; reason: string } = { reason };
    if (newName && newName !== p.name) body.name = newName;
    if (newKey && newKey !== p.key) body.key = newKey;
    if (!body.name && !body.key) {
      toast("Nothing changed.", "info");
      return;
    }
    try {
      const done = await withFreshSignIn(() => updateProduct(p.key, body));
      if (body.key && product?.key === p.key) goTo(done.product.key, env?.key ?? "");
      const notes = done.notes.length ? ` ${done.notes.join(" ")}` : "";
      toast(`${done.product.name} (${done.product.key}) saved.${notes}`, done.notes.length ? "warn" : "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: keys.products });
    }
  };
  const remove = async () => {
    const count = p.environments.length;
    const reason = await ask({
      title: `Delete ${p.name} (${p.key})?`,
      content: (
        <DeleteWarning
          what="application"
          keyName={p.key}
          removed={`its ${count} environment${count === 1 ? "" : "s"}, their maps, its rules, actions and settings`}
        />
      ),
      typeToConfirm: p.key,
      reason: "Why",
      tone: "critical",
      ok: "Delete application",
    });
    if (reason === null) return;
    try {
      const done = await withFreshSignIn(() => deleteProduct(p.key, p.key, reason));
      if (product?.key === p.key) goTo("", "");
      const notes = done.notes.length ? ` ${done.notes.join(" ")}` : "";
      toast(`${deletedText(done)}${notes}`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: keys.products });
    }
  };
  const add = async () => {
    const key = name.trim().toUpperCase();
    if (!key) return;
    const reason = await ask({
      title: `Add ${key} to ${p.name}?`,
      body: "It starts Supervised (every fix needs a person's approval), with an empty map. Aegis reads its logs once its map has a saved log source, and runs approved fixes once it has an Action endpoint.",
      reason: "Reason",
      ok: "Add environment",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => post<Product>(`/api/v1/products/${p.key}/environments`, { key, reason }));
      setName("");
      toast(`${key} added to ${p.name}. Build its map next.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: keys.products });
    }
  };
  return (
    <section className="panel" id={`app-${p.key}`}>
      <div className="panel__head">
        <h2>
          {p.name} <span className="mono small muted">{p.key}</span>
        </h2>
        <span className="panel__meta">
          {p.environments.length} environment{p.environments.length === 1 ? "" : "s"}
        </span>
        {can.admin && (
          <>
            <button className="btn btn--sm" onClick={() => void edit()}>
              Edit
            </button>
            <button className="btn btn--sm btn--bad" onClick={() => void remove()}>
              Delete
            </button>
          </>
        )}
      </div>
      <div className="tbl-wrap">
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Environment</th>
              <th scope="col">Mode</th>
              <th scope="col">Map</th>
              <th scope="col">Logs (Loki)</th>
              <th scope="col">Fixes (Action endpoint)</th>
              <th scope="col">Default owner</th>
              <th scope="col" />
            </tr>
          </thead>
          <tbody>
            {p.environments.map((e) => (
              <EnvRow key={e.key} p={p} e={e} />
            ))}
          </tbody>
        </table>
      </div>
      {can.admin && (
        <div className="row" style={{ marginTop: 12 }}>
          <input
            className="ctl mono"
            placeholder="New environment, e.g. SIT"
            style={{ maxWidth: 240 }}
            value={name}
            maxLength={32}
            onChange={(e) => setName(e.target.value.replace(/[^A-Za-z0-9_]/g, ""))}
            onKeyDown={(e) => e.key === "Enter" && void add()}
          />
          <button className="btn btn--sm" onClick={() => void add()} disabled={!name.trim()}>
            Add environment
          </button>
          <span className="hint">
            It starts Supervised, with an empty map.
          </span>
        </div>
      )}
    </section>
  );
}

function EnvRow({ p, e }: { p: Product; e: Environment }) {
  const navigate = useNavigate();
  const { can, withFreshSignIn } = useSession();
  const { product, env, goTo } = useScope();
  const { ask, askDetailed, toast } = useOverlays();
  const queries = useQueryClient();
  const refresh = () => {
    void queries.invalidateQueries({ queryKey: keys.products });
    void queries.invalidateQueries({ queryKey: ["maps", p.key] });
  };
  const here = product?.key === p.key && env?.key === e.key;
  const rename = async () => {
    const result = await askDetailed({
      title: `Rename ${p.key}/${e.key}`,
      body: "A new key moves every incident, signal and setting that names the environment. It is refused while incidents, approvals or code fixes are open in it.",
      extra: { label: "New key", hint: "Capitals, digits and _, starting with a letter (e.g. SIT).", min: 1, max: 32 },
      reason: "Reason",
      ok: "Rename",
    });
    if (result === null) return;
    const key = result.extra.trim().toUpperCase();
    if (!key || key === e.key) return;
    try {
      await withFreshSignIn(() => renameEnvironment(p.key, e.key, key, result.reason));
      if (here) goTo(p.key, key);
      toast(`${p.key}/${e.key} is now ${p.key}/${key}. Aegis reads its logs from the start of the look-back again.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh();
    }
  };
  const remove = async () => {
    const reason = await ask({
      title: `Delete ${p.key}/${e.key}?`,
      content: <DeleteWarning what="environment" keyName={e.key} removed="its map, probes and settings" />,
      typeToConfirm: e.key,
      reason: "Why",
      tone: "critical",
      ok: "Delete environment",
    });
    if (reason === null) return;
    try {
      const done = await withFreshSignIn(() => deleteEnvironment(p.key, e.key, e.key, reason));
      if (here) goTo(p.key, "");
      toast(deletedText(done), "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh();
    }
  };
  const types = useQuery({ queryKey: ["maps", "types"], queryFn: fetchTypes, staleTime: 600_000 });
  const map = useQuery({ queryKey: ["maps", p.key, e.key], queryFn: () => fetchMap(p.key, e.key) });
  const s = map.data && types.data ? setupOf(e, map.data, typeIndex(types.data.types)) : null;
  return (
    <tr>
      <td className="mono">{e.key}</td>
      <td>
        <ModeChip m={e.mode} />
      </td>
      {map.isError || types.isError ? (
        <td colSpan={4} className="small">
          <Chip tone="bad">Couldn't read its map</Chip>{" "}
          <span className="hint">{String(((map.error ?? types.error) as Error | null)?.message ?? "")}</span>
        </td>
      ) : !s ? (
        <td colSpan={4} className="hint">
          Reading its map…
        </td>
      ) : (
        <>
          <td>{s.map.version ? `v${s.map.version} · ${s.boxes.length} boxes` : <Chip tone="warn">Not built</Chip>}</td>
          <td>
            {s.log ? (
              <Chip tone="ok" icon={false}>
                <Icon name="check" size={12} /> {s.log}
              </Chip>
            ) : (
              <Chip tone="warn">Not set: nothing detected</Chip>
            )}
          </td>
          <td>
            {s.actions ? (
              <Chip tone="ok" icon={false}>
                <Icon name="check" size={12} /> {s.actions.name}
              </Chip>
            ) : (
              <Chip>Not set: fixes can't run</Chip>
            )}
          </td>
          <td className="small">{s.owner ?? <span className="muted">none</span>}</td>
        </>
      )}
      <td className="num">
        <div className="row" style={{ justifyContent: "flex-end" }}>
          <button className={`btn btn--sm ${s && s.done < s.of ? "btn--primary" : ""}`} onClick={() => navigate(`/apps/${p.key}/${e.key}`)}>
            {s && s.done < s.of ? `Set up · ${s.done}/${s.of}` : "Settings"}
          </button>
          {can.admin && (
            <>
              <button className="btn btn--sm" onClick={() => void rename()}>
                Rename
              </button>
              <button className="btn btn--sm btn--bad" onClick={() => void remove()}>
                Delete
              </button>
            </>
          )}
        </div>
      </td>
    </tr>
  );
}
