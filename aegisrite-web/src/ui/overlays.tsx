/* The prototype's dialog (ask), toasts (toast) and their markup. A dialog that asks for a reason won't close on OK
   until the reason is 3 to 500 characters, as the backend requires; every reason is written to the audit ledger. */

import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { Icon } from "./kit";

export interface AskOptions {
  title: string;
  body?: ReactNode;
  /** Extra content between the body and the reason, such as a choice. */
  content?: ReactNode;
  /** The reason box's label; left out, the dialog asks for no reason. */
  reason?: string;
  reasonOptional?: boolean;
  reasonDefault?: string;
  /** A second, optional box under the reason (such as an instruction for an agent): read with `askDetailed`. */
  extra?: { label: string; hint?: string; maxLength?: number; min?: number; max?: number };
  /** With an `extra` text, the reason may be left empty (an optional reason); the dialog then needs one of the two. */
  reasonOrExtra?: boolean;
  /** A password box's label: the dialog then resolves to what was typed there, never shown or kept. */
  secret?: string;
  /** For what cannot be undone: the person types this text back, and OK stays disabled until it matches. */
  typeToConfirm?: string;
  ok: string;
  tone?: "primary" | "bad" | "critical";
}

type ToastTone = "ok" | "bad" | "info" | "warn";
interface Toast {
  id: number;
  text: ReactNode;
  tone: ToastTone;
}

interface Overlays {
  /** Resolves to the reason ("" when none was asked for), or null when cancelled. */
  ask: (options: AskOptions) => Promise<string | null>;
  /** Like `ask`, with the `extra` box's text too ("" when left empty); null when cancelled. */
  askDetailed: (options: AskOptions) => Promise<AskResult | null>;
  toast: (text: ReactNode, tone?: ToastTone) => void;
}

const OverlayContext = createContext<Overlays | null>(null);

export interface AskResult {
  reason: string;
  extra: string;
}

interface Open extends AskOptions {
  resolve: (result: AskResult | null) => void;
}

export function OverlayProvider({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState<Open | null>(null);
  const [toasts, setToasts] = useState<Toast[]>([]);
  const seq = useRef(0);

  const askDetailed = useCallback(
    (options: AskOptions) => new Promise<AskResult | null>((resolve) => setOpen({ ...options, resolve })),
    [],
  );
  const ask = useCallback(async (options: AskOptions) => (await askDetailed(options))?.reason ?? null, [askDetailed]);
  const toast = useCallback((text: ReactNode, tone: ToastTone = "info") => {
    const id = ++seq.current;
    setToasts((all) => [...all.slice(-3), { id, text, tone }]);
    window.setTimeout(() => setToasts((all) => all.filter((t) => t.id !== id)), 4200);
  }, []);

  const close = (result: AskResult | null) => {
    open?.resolve(result);
    setOpen(null);
  };

  return (
    <OverlayContext.Provider value={{ ask, askDetailed, toast }}>
      {children}
      {open && <Dialog options={open} onClose={close} />}
      <div className="toasts" role="status" aria-live="polite" aria-atomic="false">
        {toasts.map((t) => (
          <div key={t.id} className={`toast toast--${t.tone}`}>
            <Icon name={t.tone === "ok" ? "check" : t.tone === "bad" ? "octagon" : "info"} />
            <span>{t.text}</span>
          </div>
        ))}
      </div>
    </OverlayContext.Provider>
  );
}

function Dialog({ options, onClose }: { options: AskOptions; onClose: (result: AskResult | null) => void }) {
  const [reason, setReason] = useState(options.reasonDefault ?? "");
  const [extra, setExtra] = useState("");
  const [secret, setSecret] = useState("");
  const [typed, setTyped] = useState("");
  const confirmed = !options.typeToConfirm || typed.trim().toUpperCase() === options.typeToConfirm.toUpperCase();
  const [error, setError] = useState("");
  const [extraError, setExtraError] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  const secretBox = useRef<HTMLInputElement>(null);

  useEffect(() => {
    (secretBox.current ?? box.current)?.focus();
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose(null);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const ok = () => {
    if (!confirmed) return;
    if (options.secret) {
      if (!secret) {
        setError(`Enter your ${options.secret.toLowerCase()}.`);
        return;
      }
      onClose({ reason: secret, extra: "" });
      return;
    }
    const text = reason.trim();
    const more = extra.trim();
    const { min, max } = options.extra ?? {};
    const moreProblem =
      options.extra && more && ((min != null && more.length < min) || (max != null && more.length > max))
        ? `${options.extra.label} needs ${min ?? 0} to ${max ?? "any number of"} characters.`
        : "";
    setExtraError(moreProblem);
    // With reasonOrExtra the reason may be empty when the extra text is there; a reason that is given is still 3 or more.
    const extraStands = !!options.reasonOrExtra && more.length > 0 && !moreProblem;
    let reasonProblem = "";
    if (options.reason && !options.reasonOptional && text.length < 3 && !(extraStands && text.length === 0)) {
      reasonProblem = !options.reasonOrExtra
        ? "Please give a reason (3 characters or more)."
        : text.length === 0
          ? `Give a reason, or fill in "${options.extra?.label ?? "the other box"}".`
          : "A reason needs 3 characters or more.";
    }
    setError(reasonProblem);
    if (reasonProblem || moreProblem) return;
    onClose({ reason: options.reason ? text : "", extra: more });
  };

  return (
    <div className="scrim" onClick={(e) => e.target === e.currentTarget && onClose(null)}>
      <div className="modal" role="dialog" aria-modal="true" aria-label={options.title}>
        <div className="modal__title">{options.title}</div>
        {options.body && <p className="small">{options.body}</p>}
        {options.content}
        {options.secret && (
          <label className="field">
            {options.secret}
            <input
              ref={secretBox}
              className="ctl"
              type="password"
              autoComplete="current-password"
              value={secret}
              onChange={(e) => setSecret(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && ok()}
            />
            <span className="field__error">{error}</span>
          </label>
        )}
        {options.reason && !options.secret && (
          <label className="field">
            {options.reason}
            <textarea ref={box} className="ctl" rows={3} maxLength={500} value={reason} onChange={(e) => setReason(e.target.value)} />
            <span className="field__hint">
              {options.reasonOptional
                ? "Optional."
                : options.reasonOrExtra
                  ? `Optional when you fill in "${options.extra?.label ?? "the other box"}"; 3 to 500 characters.`
                  : "Required, 3 to 500 characters."}{" "}
              Written to the audit ledger.
            </span>
            <span className="field__error">{error}</span>
          </label>
        )}
        {options.extra && !options.secret && (
          <label className="field">
            {options.extra.label}
            <textarea
              className="ctl"
              rows={3}
              maxLength={options.extra.max == null ? (options.extra.maxLength ?? 500) : undefined}
              value={extra}
              onChange={(e) => setExtra(e.target.value)}
            />
            {options.extra.hint && <span className="field__hint">{options.extra.hint}</span>}
            <span className="field__error">{extraError}</span>
          </label>
        )}
        {options.typeToConfirm && (
          <label className="field">
            <span>
              Type <b className="mono">{options.typeToConfirm}</b> to confirm
            </span>
            <input
              className="ctl mono"
              autoComplete="off"
              spellCheck={false}
              value={typed}
              onChange={(e) => setTyped(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && ok()}
            />
          </label>
        )}
        <div className="modal__foot">
          <button className="btn" onClick={() => onClose(null)}>
            Cancel
          </button>
          <button className={`btn btn--${options.tone ?? "primary"}`} onClick={ok} disabled={!confirmed}>
            {options.ok}
          </button>
        </div>
      </div>
    </div>
  );
}

export function useOverlays(): Overlays {
  const found = useContext(OverlayContext);
  if (!found) throw new Error("useOverlays must be used inside OverlayProvider");
  return found;
}
