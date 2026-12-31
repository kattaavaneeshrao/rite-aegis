/* Choosing a password with a one-time link (story A-02): the page an Admin's link opens (#/password?token=…), and the
   step after a first sign-in with a password someone else set. The backend checks the password; this only helps. */

import { useEffect, useState, type ReactNode } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { readPasswordLink, setPasswordWithLink, type PasswordLink } from "../api/auth";
import { useSession } from "../session";
import { Icon } from "../ui/kit";

const PURPOSE: Record<PasswordLink["purpose"], string> = {
  welcome: "Welcome to Aegis. Choose the password you'll sign in with.",
  reset: "An Admin reset your password. Choose a new one.",
  first_sign_in: "That password was set for you and works once. Choose your own.",
};

/** The new-password form. `onDone` gets the password chosen, once the backend has taken it. */
export function NewPasswordForm({ token, email, onDone }: { token: string; email: string; onDone: (password: string) => Promise<void> | void }) {
  const { config } = useSession();
  const [password, setPassword] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const min = config?.password_min_length ?? 12;

  const save = async () => {
    setError(null);
    if (password.length < min) return setError(`Use at least ${min} characters.`);
    if (password !== again) return setError("The two don't match.");
    setBusy(true);
    try {
      await setPasswordWithLink(token, password);
      await onDone(password);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        void save();
      }}
    >
      <input type="email" autoComplete="username" value={email} readOnly hidden />
      <label className="field">
        New password
        <input className="ctl" type="password" autoComplete="new-password" required value={password} onChange={(e) => setPassword(e.target.value)} />
        <span className="field__hint">At least {min} characters, and not your email. A few words you'll remember work well.</span>
      </label>
      <label className="field">
        The same again
        <input className="ctl" type="password" autoComplete="new-password" required value={again} onChange={(e) => setAgain(e.target.value)} />
      </label>
      {error && <p className="field__error">{error}</p>}
      <button className="btn btn--primary signin__ms" type="submit" disabled={busy}>
        {busy ? "Saving…" : "Save my password"}
      </button>
    </form>
  );
}

/** The sign-in screen's frame, for both pages. */
export function SignInFrame({ children }: { children: ReactNode }) {
  return (
    <main className="signin">
      <section className="signin__brand">
        <img className="signin__wm" src="/brand/rite-mark-512.png" alt="" />
        <img className="signin__arc" src="/brand/deco-arc-dotted.png" alt="" />
        <img className="signin__lockup" src="/brand/rite-logo-lockup-white.png" alt="Rite" />
        <p className="signin__legal">© 2026 Rite. All rights reserved.</p>
      </section>
      <section className="signin__form">
        <div className="signin__box">{children}</div>
      </section>
    </main>
  );
}

/** The page a one-time link opens. */
export function ChoosePassword() {
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const token = params.get("token") ?? "";
  const [link, setLink] = useState<PasswordLink | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  useEffect(() => {
    if (!token) {
      setProblem("This link is incomplete. Ask an Admin for a new one.");
      return;
    }
    readPasswordLink(token)
      .then(setLink)
      .catch((err: unknown) => setProblem(err instanceof Error ? err.message : String(err)));
  }, [token]);

  return (
    <SignInFrame>
      <h1>{done ? "Password saved" : link ? `Hello, ${link.name}` : "Choose a password"}</h1>
      {problem ? (
        <div className="banner banner--bad">
          <Icon name="octagon" size={18} />
          <div className="banner__body">{problem}</div>
        </div>
      ) : done ? (
        <>
          <p className="muted small">Sign in with your email and the password you just chose.</p>
          <button className="btn btn--primary signin__ms" onClick={() => navigate("/", { replace: true })}>
            Go to sign-in
          </button>
        </>
      ) : !link ? (
        <p className="muted small">Checking your link…</p>
      ) : (
        <>
          <p className="muted small">{PURPOSE[link.purpose]}</p>
          <p className="small">
            <b>{link.email}</b> · this link works once, until {new Date(link.expires_at).toLocaleString()}.
          </p>
          <NewPasswordForm token={token} email={link.email} onDone={() => setDone(true)} />
        </>
      )}
    </SignInFrame>
  );
}
