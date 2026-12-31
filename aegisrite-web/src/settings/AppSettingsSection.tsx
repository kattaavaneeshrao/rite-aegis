/* Settings, Apps: the per-application values (silence timeout, probe failures before a ticket, Oversight's watch). Each
   shows the server's default until an Admin overrides it for the application or for one environment. */

import { useState } from "react";
import { Link } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { appSettingsKey, effectiveOf, fetchAppSettings, saveAppSetting, type AppSetting } from "../api/settings";
import type { Product } from "../api/types";
import { useScope } from "../console";
import { useSession } from "../session";
import { Chip, Empty, Failed, Loading } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

export function AppSettingsSection() {
  const { products } = useScope();
  const { can } = useSession();
  if (!can.admin) return <Empty title="Settings are for Admins.">Ask an Admin to change an application's settings.</Empty>;
  return (
    <>
      <div className="page-head">
        <h1>Apps</h1>
        <Link className="btn btn--sm btn--primary" to="/settings/add-app">
          Add an app
        </Link>
      </div>
      <p className="lede">
        Each application can use its own timings. Until you change one it uses the server's value (shown as the default). Choose an
        environment to set a value for that environment alone.
      </p>
      <div className="stack">
        {products.map((p) => (
          <ProductSettings key={p.key} p={p} />
        ))}
      </div>
    </>
  );
}

function ProductSettings({ p }: { p: Product }) {
  const q = useQuery({ queryKey: appSettingsKey(p.key), queryFn: () => fetchAppSettings(p.key) });
  const [env, setEnv] = useState<string>("");
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          {p.name} <span className="mono small muted">{p.key}</span>
        </h2>
        <label className="row small">
          <span className="muted">Applies to</span>
          <select className="ctl" aria-label={`${p.name} environment`} value={env} onChange={(e) => setEnv(e.target.value)}>
            <option value="">All environments</option>
            {(q.data?.environments ?? p.environments.map((e) => e.key)).map((k) => (
              <option key={k} value={k}>
                {k} only
              </option>
            ))}
          </select>
        </label>
      </div>
      {q.isError ? (
        <Failed what={`${p.name}'s settings`} error={q.error} />
      ) : !q.data ? (
        <Loading what="settings" />
      ) : (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">Setting</th>
                <th scope="col">Default (server)</th>
                <th scope="col">In force here</th>
                <th scope="col">Override</th>
                <th scope="col" />
              </tr>
            </thead>
            <tbody>
              {q.data.settings.map((s) => (
                <SettingRow key={`${s.key}:${env}`} product={p} s={s} env={env || null} />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function SettingRow({ product, s, env }: { product: Product; s: AppSetting; env: string | null }) {
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const own = env ? s.environment_values[env] : s.product_value;
  const [text, setText] = useState(own === undefined || own === null ? "" : String(own));
  const now = effectiveOf(s, env);
  const where = env ? `${product.name} ${env}` : product.name;
  const parsed = text.trim() === "" ? null : Number(text);
  const valid = parsed === null || (Number.isInteger(parsed) && parsed >= s.low && parsed <= s.high);
  const changed = (own ?? null) !== parsed;

  const save = async (value: number | null) => {
    const reason = await ask({
      title:
        value === null
          ? `Use the default ${s.label.toLowerCase()} for ${where}?`
          : `Set ${s.label.toLowerCase()} for ${where} to ${value} ${s.unit}?`,
      body: value === null ? `${where} goes back to the server's ${s.default} ${s.unit}.` : s.help,
      reason: "Reason",
      ok: value === null ? "Use the default" : "Save",
    });
    if (reason === null) return;
    try {
      const saved = await withFreshSignIn(() => saveAppSetting(product.key, s.key, value, env, reason));
      queries.setQueryData(appSettingsKey(product.key), saved);
      if (value === null) setText("");
      toast(`${s.label} for ${where}: ${value === null ? "back to the default" : `${value} ${s.unit}`}.`, "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };

  return (
    <tr>
      <td>
        <b>{s.label}</b>
        <div className="hint">{s.help}</div>
      </td>
      <td className="mono">
        {s.default} {s.unit}
      </td>
      <td>
        <span className="mono">
          {now.value} {s.unit}
        </span>{" "}
        {now.from === "default" ? (
          <Chip>Default</Chip>
        ) : (
          <Chip tone="info">{now.from === "environment" ? "This environment" : "Application"}</Chip>
        )}
      </td>
      <td>
        <input
          className="ctl mono"
          style={{ maxWidth: 140 }}
          inputMode="numeric"
          aria-label={`${s.label} for ${where}`}
          placeholder={String(s.default)}
          value={text}
          onChange={(e) => setText(e.target.value.replace(/[^0-9]/g, ""))}
        />
        {!valid && (
          <div className="hint">
            {s.low} to {s.high} {s.unit}
          </div>
        )}
      </td>
      <td className="num">
        <div className="row" style={{ justifyContent: "flex-end" }}>
          <button className="btn btn--sm btn--primary" disabled={!changed || !valid || parsed === null} onClick={() => void save(parsed)}>
            Save
          </button>
          <button className="btn btn--sm" disabled={own === undefined || own === null} onClick={() => void save(null)}>
            Use default
          </button>
        </div>
      </td>
    </tr>
  );
}
