/* The sign-in screen: the prototype's markup. An email and password, Microsoft from the browser
   (src/auth/microsoft.ts), or both, as SIGN_IN_METHODS says. Only people an Admin added get in (story A-02). */

import { useState } from "react";
import { Icon } from "../ui/kit";
import { useSession } from "../session";
import { NewPasswordForm } from "./ChoosePassword";

const POINTS: [string, string][] = [
  ["Detects and explains", "Watches logs and health, and says what went wrong in plain language"],
  ["Acts only when allowed", "Safety gates and your approval come before any fix runs"],
  ["Records every step", "A tamper-evident audit trail of what was seen, decided and done"],
];
// Why the backend sent someone back here after Microsoft (?signin_error=...).
const SIGNIN_ERRORS: Record<string, string> = {
  NOT_A_PERSON: "Your account hasn't been added to Aegis yet. Ask an Admin to add you under People.",
  WRONG_TENANT: "Only Rite accounts can sign in.",
};

export function SignIn() {
  const { config, configError, notice, signIn, startMicrosoft } = useSession();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // A password someone else set works once: the backend answers with a link to choose a new one.
  const [changeToken, setChangeToken] = useState<string | null>(null);
  const backendError = new URLSearchParams(window.location.search).get("signin_error");
  const passwords = !!config?.methods.includes("password");
  const microsoft = !!config?.methods.includes("microsoft");

  const passwordSignIn = async () => {
    setBusy(true);
    setError(null);
    try {
      const token = await signIn(email.trim(), password);
      if (token) {
        setChangeToken(token);
        setPassword("");
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <main className="signin">
      <section className="signin__brand">
        <img className="signin__wm" src="/brand/rite-mark-512.png" alt="" />
        <img className="signin__arc" src="/brand/deco-arc-dotted.png" alt="" />
        <img className="signin__lockup" src="/brand/rite-logo-lockup-white.png" alt="Rite" />
        <div className="signin__pitch">
          <div className="signin__eyebrow">Aegis · Self-healing monitoring</div>
          <p className="signin__headline">
            <span>Keeps Rite applications healthy.</span>
          </p>
          <p className="signin__sub">
            Aegis watches your applications, explains what went wrong in plain language and, where a fix is approved,
            puts it right.
          </p>
          <ol className="signin__points">
            {POINTS.map(([t, b], i) => (
              <li key={t}>
                <div>
                  <b>{t}</b>
                  <span>{b}</span>
                </div>
                <i>{String(i + 1).padStart(2, "0")}</i>
              </li>
            ))}
          </ol>
        </div>
        <p className="signin__legal">© 2026 Rite. All rights reserved.</p>
      </section>
      <section className="signin__form">
        <div className="signin__box">
          <h1>{changeToken ? "Choose your password" : "Welcome back"}</h1>
          {configError && (
            <div className="banner banner--bad">
              <Icon name="octagon" size={18} />
              <div className="banner__body">
                <b>Aegis can't be reached.</b> {configError}
              </div>
            </div>
          )}
          {(notice || backendError) && !changeToken && (
            <div className={`banner ${backendError ? "banner--bad" : ""}`}>
              <Icon name="info" size={18} />
              <div className="banner__body">{backendError ? SIGNIN_ERRORS[backendError] ?? "Signing in didn't work. Try again." : notice}</div>
            </div>
          )}
          {changeToken ? (
            <>
              <p className="muted small">The password you used was set for you and works once. Choose your own to carry on.</p>
              <NewPasswordForm
                token={changeToken}
                email={email.trim()}
                onDone={async (chosen) => {
                  setChangeToken(null);
                  await signIn(email.trim(), chosen);
                }}
              />
            </>
          ) : (
            <>
              {passwords && (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    void passwordSignIn();
                  }}
                >
                  <label className="field">
                    Email
                    <input className="ctl" type="email" autoComplete="username" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="you@rite.digital" />
                  </label>
                  <label className="field">
                    Password
                    <input className="ctl" type="password" autoComplete="current-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
                  </label>
                  {error && <p className="field__error">{error}</p>}
                  <button className="btn btn--primary signin__ms" type="submit" disabled={busy}>
                    {busy ? "Signing in…" : "Sign in"}
                  </button>
                  <p className="signin__note">Forgot your password? Ask an Admin to reset it; they'll give you a link to choose a new one.</p>
                </form>
              )}
              {passwords && microsoft && <div className="signin__or">or</div>}
              {microsoft && (
                <>
                  <button
                    type="button"
                    className="btn signin__ms"
                    onClick={() => void startMicrosoft().catch((err) => setError(err instanceof Error ? err.message : String(err)))}
                  >
                    <img src="/brand/microsoft-logo.svg" width={18} height={18} alt="" /> Sign in with Microsoft
                  </button>
                  <p className="signin__note">
                    With your Rite Microsoft account. Your role comes from Aegis, set by an Admin; your name, picture and job details
                    come from the company directory.
                  </p>
                </>
              )}
              <div className="signin__trust">
                <span>
                  <Icon name="lock" size={14} /> Only people an Admin added
                </span>
                <span>
                  <Icon name="shield" size={14} /> Every sign-in is recorded
                </span>
              </div>
            </>
          )}
        </div>
      </section>
    </main>
  );
}
