/* The page a Teams card's or email's button opens (#/act/<token>): what the button would do, to which incident, and one
   confirm. Signed out, the console's gate shows the sign-in first and brings the person back here (Microsoft's return
   address is this very page). Nothing happens until Confirm; the backend then runs the console's own action with this
   person's session, so a link opened by someone who may not decide does nothing. */

import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { UNUSABLE, confirmActLink, inputProblem, resolveActLink, type ActDone, type ActLink } from "../api/act";
import { ApiError } from "../api/client";
import { useSession } from "../session";
import { Chip, Icon, Prio } from "../ui/kit";

type State =
  | { kind: "loading" }
  | { kind: "unusable"; code: string; message: string }
  | { kind: "ready"; link: ActLink }
  | { kind: "done"; link: ActLink; done: ActDone };

// A refusal that ends the link (used, expired, nothing waiting) replaces the form; the rest is shown beside it.
const ENDS_LINK = ["ACT_LINK_USED", "ACT_LINK_EXPIRED", "ACT_NOT_WAITING"];

export function Act() {
  const { token = "" } = useParams();
  const { withFreshSignIn } = useSession();
  const [state, setState] = useState<State>({ kind: "loading" });
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    setState({ kind: "loading" });
    setValue("");
    setError(null);
    resolveActLink(token).then(
      (link) => current && setState({ kind: "ready", link }),
      (err) => {
        if (!current) return;
        const code = err instanceof ApiError ? err.code : "ERROR";
        setState({ kind: "unusable", code, message: err instanceof Error ? err.message : String(err) });
      },
    );
    return () => {
      current = false;
    };
  }, [token]);

  if (state.kind === "loading") return <p className="hint">Checking the link…</p>;

  if (state.kind === "unusable") {
    return (
      <div className="panel" style={{ maxWidth: 560 }}>
        <div className="banner banner--bad" role="alert">
          <Icon name="octagon" size={18} />
          <div className="banner__body">
            <b>{UNUSABLE[state.code] ?? "This link can't be used"}.</b> {state.message}
          </div>
        </div>
        <p className="hint">
          <Link to="/inbox">Open the Inbox</Link> to see what needs you.
        </p>
      </div>
    );
  }

  const { link } = state;
  const incidentPath = `/incident/${link.incident.id}`;

  if (state.kind === "done") {
    return (
      <div className="panel" style={{ maxWidth: 560 }}>
        <div className="banner banner--ok" role="status">
          <Icon name="check" size={18} />
          <div className="banner__body">
            <b>Done.</b> {state.done.message}
          </div>
        </div>
        <p className="hint">
          <Link to={incidentPath}>Open {link.incident.key}</Link>
        </p>
      </div>
    );
  }

  const problem = inputProblem(link, value);
  const confirm = async () => {
    setError(null);
    setBusy(true);
    try {
      const done = await withFreshSignIn(() => confirmActLink(token, link, value));
      setState({ kind: "done", link, done });
    } catch (err) {
      // The backend's refusal, in its own words: a second-person rule, a role, a changed question, a typo.
      if (err instanceof ApiError && ENDS_LINK.includes(err.code)) {
        setState({ kind: "unusable", code: err.code, message: err.message });
      } else setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="panel" style={{ maxWidth: 560 }}>
      <div className="page-head">
        <h1>{link.verb}?</h1>
      </div>
      <p>
        <Link to={incidentPath}>
          <b>{link.incident.key}</b> {link.incident.title}
        </Link>
      </p>
      <p className="hint">
        <Prio p={link.incident.priority} /> <Chip>{link.incident.product}</Chip> <Chip>{link.incident.environment}</Chip> · from{" "}
        {link.channel === "teams" ? "Teams" : "an email"}
      </p>
      {link.lines.length > 0 && (
        <ul>
          {link.lines.map((line, i) => (
            <li key={i}>{line}</li>
          ))}
        </ul>
      )}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (!problem && !busy) void confirm();
        }}
      >
        <label className="field">
          {link.input.label}
          <textarea className="ctl" rows={3} value={value} onChange={(e) => setValue(e.target.value)} />
        </label>
        {problem && value.length > 0 && <p className="field__error">{problem}</p>}
        {error && (
          <p className="field__error" role="alert">
            {error}
          </p>
        )}
        <p>
          <button type="submit" className={`btn ${link.tone === "danger" ? "btn--bad" : "btn--primary"}`} disabled={busy || problem !== null}>
            {busy ? "Working…" : `Confirm: ${link.verb.toLowerCase()}`}
          </button>{" "}
          <Link className="btn btn--ghost" to={incidentPath}>
            Not now
          </Link>
        </p>
      </form>
    </div>
  );
}
