/* Changing your own password (story A-02): the current one, then the new one twice. Your other sessions end; this
   browser carries on. The backend checks the password; this only helps. */

import { useState } from "react";
import { useSession } from "../session";
import { useOverlays } from "../ui/overlays";

export function ChangePassword({ close }: { close: () => void }) {
  const { config, user, changePassword } = useSession();
  const { toast } = useOverlays();
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const min = config?.password_min_length ?? 12;

  const save = async () => {
    setError(null);
    if (next.length < min) return setError(`Use at least ${min} characters.`);
    if (next !== again) return setError("The two new ones don't match.");
    setBusy(true);
    try {
      await changePassword(current, next);
      toast("Password changed. You're signed out everywhere else.", "ok");
      close();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="scrim" onClick={(e) => e.target === e.currentTarget && close()}>
      <form
        className="modal"
        role="dialog"
        aria-modal="true"
        aria-label="Change your password"
        onSubmit={(e) => {
          e.preventDefault();
          void save();
        }}
      >
        <div className="modal__title">Change your password</div>
        <input type="email" autoComplete="username" value={user?.email ?? ""} readOnly hidden />
        <label className="field">
          Current password
          <input className="ctl" type="password" autoComplete="current-password" required autoFocus value={current} onChange={(e) => setCurrent(e.target.value)} />
        </label>
        <label className="field">
          New password
          <input className="ctl" type="password" autoComplete="new-password" required value={next} onChange={(e) => setNext(e.target.value)} />
          <span className="field__hint">At least {min} characters, and not your email.</span>
        </label>
        <label className="field">
          The new one again
          <input className="ctl" type="password" autoComplete="new-password" required value={again} onChange={(e) => setAgain(e.target.value)} />
        </label>
        {error && <p className="field__error">{error}</p>}
        <div className="modal__foot">
          <button className="btn" type="button" onClick={close}>
            Cancel
          </button>
          <button className="btn btn--primary" type="submit" disabled={busy}>
            {busy ? "Saving…" : "Change password"}
          </button>
        </div>
      </form>
    </div>
  );
}
