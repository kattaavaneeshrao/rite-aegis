/* Suggest an application's log mapping from an environment's recent Loki lines (Admin). Code reads the lines first; the
   AI model is asked only about what code couldn't find, and only when the box is ticked. The answer is shown for review:
   "Use this draft" puts it in the editor unsaved, and the Admin saves it there with a reason as usual. */

import { useEffect, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { suggestLogMapping, type LogMappingBody, type LogMappingSuggestion, type SuggestedSample } from "../api/catalog";
import { useHere } from "../console";
import { useSession } from "../session";
import { Chip, Icon } from "../ui/kit";

const FIELD_LABEL: Record<string, string> = { level: "Level", component: "Component", entity: "Entity", request_id: "Request id" };

const MODEL_OUTCOME: Record<string, string> = {
  not_asked: "Code found everything; the model wasn't needed",
  used: "The model filled some gaps (marked)",
  no_change: "The model was asked but found nothing better",
  no_model: "No AI model is linked to the Assistant agent",
  model_down: "The AI model is unavailable right now",
  invalid_answer: "The model's answer couldn't be used",
  off: "Not asked: you unticked the AI option",
  paused: "The Assistant agent is paused for this environment, so the model wasn't asked",
};

/** The suggestion's `model` outcome in plain words. */
export const modelOutcome = (model: string) => MODEL_OUTCOME[model] ?? `The model couldn't be asked (${model})`;

const pct = (share: number) => `${Math.round(share * 100)}%`;

function Examples({ values }: { values: string[] }) {
  if (!values.length) return <span className="muted">none</span>;
  return (
    <span className="row" style={{ gap: 4 }}>
      {values.slice(0, 5).map((v, n) => (
        <code key={n} className="mono small">
          {v}
        </code>
      ))}
    </span>
  );
}

function Sample({ sample }: { sample: SuggestedSample }) {
  const read: [string, string | null][] = [
    ["Level", sample.level],
    ["Component", sample.component],
    ["Entity", sample.entity],
    ["Request id", sample.request_id],
  ];
  const attrs = Object.entries(sample.attributes ?? {});
  const labels = Object.entries(sample.labels ?? {});
  return (
    <li className="inset">
      <pre className="code">{sample.text}</pre>
      <table className="kv" style={{ marginTop: 6 }}>
        <tbody>
          {read.map(([label, value]) => (
            <tr key={label}>
              <th scope="row">{label}</th>
              <td className="mono">{value ?? <span className="muted">not read</span>}</td>
            </tr>
          ))}
          <tr>
            <th scope="row">Attributes</th>
            <td className="mono">{attrs.length ? attrs.map(([k, v]) => `${k}=${v}`).join(", ") : <span className="muted">none</span>}</td>
          </tr>
          {labels.length > 0 && (
            <tr>
              <th scope="row">Stream labels</th>
              <td className="mono small">{labels.map(([k, v]) => `${k}=${v}`).join(", ")}</td>
            </tr>
          )}
        </tbody>
      </table>
    </li>
  );
}

function Review({ s, environment, onUse, onClose }: { s: LogMappingSuggestion; environment: string; onUse: () => void; onClose: () => void }) {
  const formats = Object.entries(s.formats ?? {});
  return (
    <div className="inset" style={{ marginTop: 8 }} role="region" aria-label="Suggested log mapping">
      <div className="row">
        <b>
          Suggested from {s.lines} line{s.lines === 1 ? "" : "s"} of {environment}
        </b>
        {formats.length > 0 && <span className="hint">Formats: {formats.map(([f, n]) => `${f}: ${n}`).join(", ")}</span>}
        <span className="spacer" />
        <Chip tone={s.model === "used" ? "ai" : "neutral"}>{modelOutcome(s.model)}</Chip>
      </div>

      <div className="tbl-wrap" style={{ marginTop: 8 }}>
        <table className="tbl">
          <thead>
            <tr>
              <th scope="col">Field</th>
              <th scope="col">Filled</th>
              <th scope="col">Sources</th>
              <th scope="col">Examples</th>
            </tr>
          </thead>
          <tbody>
            {s.fields.map((f) => (
              <tr key={f.field}>
                <td>
                  <b>{FIELD_LABEL[f.field] ?? f.field}</b> {f.by_model && <Chip tone="ai">suggested by the AI</Chip>}
                  {f.note && <span className="sub">{f.note}</span>}
                </td>
                <td className="num">{pct(f.filled)}</td>
                <td className="small">{f.sources.length ? f.sources.join(", ") : <span className="muted">none found</span>}</td>
                <td>
                  <Examples values={f.examples} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h3 style={{ marginTop: 12 }}>Extra attributes</h3>
      {s.attributes.length ? (
        <div className="tbl-wrap">
          <table className="tbl">
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Source</th>
                <th scope="col">Filled</th>
                <th scope="col">Examples</th>
              </tr>
            </thead>
            <tbody>
              {s.attributes.map((a) => (
                <tr key={a.name}>
                  <td className="mono">{a.name}</td>
                  <td className="small">{a.source}</td>
                  <td className="num">{pct(a.filled)}</td>
                  <td>
                    <Examples values={a.examples} />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="hint">None suggested.</p>
      )}

      {s.unknown_levels.length > 0 && (
        <div className="banner banner--warn" style={{ marginTop: 12 }}>
          <Icon name="alert" size={18} />
          <div className="banner__body">
            <b>These level spellings weren't recognised:</b> <span className="mono">{s.unknown_levels.join(", ")}</span>. Add them under
            "Other spellings of levels" once the draft is in the editor.
          </div>
        </div>
      )}

      {s.notes.length > 0 && (
        <>
          <h3 style={{ marginTop: 12 }}>Notes</h3>
          <ul className="bul small">
            {s.notes.map((n, i) => (
              <li key={i}>{n}</li>
            ))}
          </ul>
        </>
      )}

      {s.samples.length > 0 && (
        <>
          <h3 style={{ marginTop: 12 }}>Sample lines, as this mapping reads them</h3>
          <ul className="stack" style={{ gap: 8, listStyle: "none", padding: 0, margin: 0 }}>
            {s.samples.map((x, i) => (
              <Sample key={i} sample={x} />
            ))}
          </ul>
        </>
      )}

      <div className="row" style={{ marginTop: 12 }}>
        <button className="btn btn--sm btn--primary" onClick={onUse}>
          <Icon name="check" /> Use this draft
        </button>
        <button className="btn btn--sm" onClick={onClose}>
          Close
        </button>
        <span className="hint">Using it fills the editor below; nothing is saved until you save the mapping.</span>
      </div>
    </div>
  );
}

/** The Suggest from Loki controls and, once answered, the review. `onUse` gets the suggested mapping; it resolves to
    whether it went into the editor (false when the Admin kept their unsaved changes). */
export function SuggestFromLoki({ onUse }: { onUse: (body: LogMappingBody) => Promise<boolean> }) {
  const { product, env } = useHere();
  const { withFreshSignIn } = useSession();
  const [chosen, setChosen] = useState<string | null>(null);
  const [useModel, setUseModel] = useState(true);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const [result, setResult] = useState<{ environment: string; suggestion: LogMappingSuggestion } | null>(null);
  const environments = product.environments.length ? product.environments : [env];
  const environment = chosen ?? env.key;
  // A "Set up log reading" link (System Health, the System Map) arrives with ?suggest=<environment>: start the
  // suggestion for it at once, so the Admin only has to check the draft and save. The parameter is dropped so a reload
  // doesn't read Loki again.
  const [params, setParams] = useSearchParams();
  const asked = params.get("suggest");
  const started = useRef(false);
  useEffect(() => {
    if (!asked || started.current) return;
    started.current = true;
    setParams((p) => (p.delete("suggest"), p), { replace: true });
    if (!environments.some((e) => e.key === asked)) return;
    setChosen(asked);
    void run(asked);
  }, [asked]);

  const run = async (environment = chosen ?? env.key) => {
    setBusy(true);
    setProblem(null);
    setResult(null);
    try {
      const suggestion = await withFreshSignIn(() => suggestLogMapping(product.key, environment, useModel));
      setResult({ environment, suggestion });
    } catch (err) {
      setProblem(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };
  const use = async () => {
    if (result && (await onUse(result.suggestion.body))) setResult(null);
  };

  return (
    <div className="inset" style={{ marginBottom: 12 }}>
      <div className="row">
        <label className="row small">
          Environment
          <select className="ctl" style={{ maxWidth: 180 }} value={environment} disabled={busy} onChange={(e) => setChosen(e.target.value)}>
            {environments.map((e) => (
              <option key={e.key} value={e.key}>
                {e.key}
              </option>
            ))}
          </select>
        </label>
        <label className="row small" style={{ cursor: "pointer" }}>
          <input type="checkbox" checked={useModel} disabled={busy} onChange={(e) => setUseModel(e.target.checked)} /> Ask the AI model about what code
          can't find
        </label>
        <button className="btn btn--sm" onClick={() => void run()} disabled={busy} aria-busy={busy}>
          <Icon name="sparkles" /> {busy ? "Reading Loki…" : "Suggest from Loki"}
        </button>
      </div>
      <p className="hint" style={{ margin: "6px 0 0" }}>
        {busy
          ? useModel
            ? "Reading recent lines and asking the model; this can take up to a minute."
            : "Reading recent lines…"
          : "Reads recent lines from the environment's Loki and suggests a mapping for you to review. Nothing is saved."}
      </p>
      {problem && (
        <div className="banner banner--bad" role="alert" style={{ marginTop: 8 }}>
          <Icon name="octagon" size={18} />
          <div className="banner__body">
            <b>Couldn't suggest a mapping.</b> {problem}
          </div>
        </div>
      )}
      {result && <Review s={result.suggestion} environment={result.environment} onUse={() => void use()} onClose={() => setResult(null)} />}
    </div>
  );
}
