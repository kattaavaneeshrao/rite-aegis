/* "Add an app": a checklist of what an application's environment needs, each step with its live status, a link to fix
   it and, where a test exists, a Test button (aegisrite-service app/services/app_readiness.py). */

import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchReadiness, readinessKey, testStep, type ReadinessStep, type StepCheck, type StepStatus } from "../api/settings";
import { useScope } from "../console";
import { useSession } from "../session";
import { Chip, Empty, Failed, Icon, Loading, type Tone } from "../ui/kit";
import { guideFor, type StepLink } from "./checklistLinks";
import { useOverlays } from "../ui/overlays";

const STATUS: Record<StepStatus, [string, Tone]> = {
  done: ["Done", "ok"],
  missing: ["Missing", "warn"],
  failing: ["Failing", "bad"],
};

export function AddApp() {
  const { products, product, env, setProduct, setEnv } = useScope();
  const { can } = useSession();
  if (!can.admin) return <Empty title="Add an app is for Admins.">Ask an Admin to set up an application.</Empty>;
  const envs = product?.environments ?? [];
  return (
    <>
      <div className="page-head">
        <h1>Add an app</h1>
        <Link className="btn btn--sm" to="/apps">
          Register an application
        </Link>
      </div>
      <p className="lede">
        What an application needs before Aegis can watch it and fix it, step by step, as it is now. Register the application, then work
        down the list; each step links to where it is fixed.
      </p>
      <div className="row" style={{ marginBottom: 12 }}>
        <select className="ctl" aria-label="Application" value={product?.key ?? ""} onChange={(e) => setProduct(e.target.value)}>
          {products.map((p) => (
            <option key={p.key} value={p.key}>
              {p.name}
            </option>
          ))}
        </select>
        <select className="ctl" aria-label="Environment" value={env?.key ?? ""} onChange={(e) => setEnv(e.target.value)}>
          {envs.map((e) => (
            <option key={e.key} value={e.key}>
              {e.key}
            </option>
          ))}
        </select>
      </div>
      {product && env ? (
        <Checklist product={product.key} env={env.key} />
      ) : (
        <Empty title="No environment yet." action={{ label: "Applications & Environments", to: "/apps" }}>Add one under Applications &amp; Environments.</Empty>
      )}
    </>
  );
}

export function Checklist({ product, env }: { product: string; env: string }) {
  const q = useQuery({ queryKey: readinessKey(product, env), queryFn: () => fetchReadiness(product, env), refetchInterval: 30_000 });
  if (q.isError) return <Failed what="the checklist" error={q.error} />;
  if (!q.data) return <Loading what="the checklist" />;
  const done = q.data.steps.filter((s) => s.status === "done").length;
  const next = q.data.steps.find((s) => s.status !== "done")?.key;
  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          {product} / {env}
        </h2>
        <span className="panel__meta">
          {q.data.ready ? "Ready" : `${done} of ${q.data.steps.length} done`}
          {" · "}
          <a onClick={() => void q.refetch()}>Check again</a>
        </span>
      </div>
      <ol className="stack" style={{ listStyle: "none", margin: 0, padding: 0 }}>
        {q.data.steps.map((s) => (
          <StepRow key={s.key} product={product} env={env} s={s} next={s.key === next} onTested={() => void q.refetch()} />
        ))}
      </ol>
    </section>
  );
}

export function StepRow({ product, env, s, next = false, onTested }: { product: string; env: string; s: ReadinessStep; next?: boolean; onTested: () => void }) {
  const { goTo } = useScope();
  const navigate = useNavigate();
  const { toast } = useOverlays();
  const [busy, setBusy] = useState(false);
  const [checks, setChecks] = useState<StepCheck[] | null>(null);
  const [label, tone] = STATUS[s.status];

  const test = async () => {
    setBusy(true);
    try {
      setChecks(await testStep(product, env, s.key));
      onTested();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setBusy(false);
    }
  };
  const guide = guideFor(s, product, env);
  const go = (l: StepLink) => {
    if (l.scoped) goTo(product, env);
    navigate(l.to);
  };
  const copy = (text: string) =>
    void navigator.clipboard.writeText(text).then(
      () => toast("Copied.", "ok"),
      () => toast("Couldn't copy: select the text and copy it.", "warn"),
    );

  return (
    <li
      className="panel"
      style={{ margin: 0, ...(next ? { borderColor: "var(--info)", boxShadow: "0 0 0 1px var(--info)" } : {}) }}
      data-step={s.key}
      data-next={next || undefined}
    >
      <div className="row" style={{ justifyContent: "space-between" }}>
        <div>
          <b>{s.label}</b>{" "}
          <Chip tone={tone} icon={false}>
            {s.status === "done" && <Icon name="check" size={12} />} {label}
          </Chip>
          {next && (
            <>
              {" "}
              <Chip tone="info" icon={false}>
                Next step
              </Chip>
            </>
          )}
          <div className="small">
            {s.status === "done" ? "Found: " : ""}
            {s.detail}
          </div>
          {guide.why && <div className="small muted">Why it matters: {guide.why}</div>}
        </div>
        <div className="row">
          {s.testable && (
            <button className="btn btn--sm" disabled={busy} onClick={() => void test()}>
              {busy ? "Testing…" : "Test"}
            </button>
          )}
          {guide.more.map((l) => (
            <button key={l.to} className="btn btn--sm" onClick={() => go(l)}>
              {l.label}
            </button>
          ))}
          <button className={`btn btn--sm${s.status === "done" ? "" : " btn--primary"}`} onClick={() => go(guide.main)}>
            {guide.main.label}
          </button>
        </div>
      </div>
      {guide.command && (
        <div className="small" style={{ marginTop: 8 }}>
          <div className="muted">{guide.command.note}</div>
          <div className="row">
            <code>{guide.command.text}</code>
            <button className="btn btn--sm" onClick={() => copy(guide.command!.text)}>
              Copy
            </button>
          </div>
        </div>
      )}
      {guide.footnote && <div className="hint" style={{ marginTop: 8 }}>{guide.footnote}</div>}
      {checks && (
        <ul className="small" style={{ margin: "8px 0 0", paddingLeft: 18 }}>
          {checks.length === 0 && <li className="muted">Nothing to test yet.</li>}
          {checks.map((c) => (
            <li key={c.name}>
              <Chip tone={c.ok ? "ok" : "bad"}>{c.ok ? "Passed" : "Failed"}</Chip> {c.name}: {c.detail}
              {c.latency_ms ? <span className="muted"> ({c.latency_ms} ms)</span> : null}
            </li>
          ))}
        </ul>
      )}
    </li>
  );
}
