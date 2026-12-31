/**
 * Who is signed in, through the backend's session cookie: with an email and password, or with Microsoft (the browser
 * goes there and back). Only people an Admin added get in (story A-02). Both behave the same afterwards:
 * - the session ends after its idle limit, with the prototype's "Still there?" warning 2 minutes before;
 * - approving, releasing the kill switch, resuming an agent and changing an environment need a recent sign-in:
 *   `withFreshSignIn` asks the person to confirm it's them, then tries once more.
 */

import { createContext, useCallback, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import {
  changePassword as apiChangePassword,
  confirmPassword,
  fetchAuthConfig,
  fetchSession,
  passwordLogin,
  signOut as apiSignOut,
  type AuthConfig,
  type Role,
  type SessionInfo,
} from "./api/auth";
import { ApiError, SESSION_ENDED_EVENT, noteInteraction, setCsrfToken } from "./api/client";
import { finishMicrosoftSignIn, isMicrosoftReturn, microsoftErrorMessage, startMicrosoftSignIn } from "./auth/microsoft";
import { Icon } from "./ui/kit";
import { useOverlays } from "./ui/overlays";

const WARN_BEFORE_MS = 2 * 60_000;
const REFRESH_EVERY_MS = 60_000;

export interface Session {
  config: AuthConfig | null;
  /** Set when the sign-in settings couldn't be read: the console can't sign anyone in. */
  configError: string | null;
  user: SessionInfo | null;
  loading: boolean;
  /** Why the last session ended, shown on the sign-in screen. */
  notice: string | null;
  can: { manage: boolean; approve: boolean; stop: boolean; admin: boolean };
  /** Signs in, or returns the one-time token for choosing a new password first (a password someone else set). */
  signIn: (email: string, password: string) => Promise<string | null>;
  /** Sends the browser to Microsoft; it comes back signed in (or says why not). */
  startMicrosoft: () => Promise<void>;
  changePassword: (current: string, next: string) => Promise<void>;
  signOut: () => Promise<void>;
  withFreshSignIn: <T>(action: () => Promise<T>) => Promise<T>;
}

const SessionContext = createContext<Session | null>(null);

export function SessionProvider({ children }: { children: ReactNode }) {
  const queries = useQueryClient();
  const { ask } = useOverlays();
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [configError, setConfigError] = useState<string | null>(null);
  const [user, setUser] = useState<SessionInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [notice, setNotice] = useState<string | null>(null);
  const [now, setNow] = useState(() => Date.now());
  const userRef = useRef<SessionInfo | null>(null);

  const adopt = useCallback((info: SessionInfo | null) => {
    userRef.current = info;
    setCsrfToken(info?.csrf_token ?? null);
    setUser(info);
  }, []);

  const refresh = useCallback(async () => {
    try {
      adopt(await fetchSession());
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) adopt(null);
    }
  }, [adopt]);

  useEffect(() => {
    const start = async () => {
      let microsoft: AuthConfig["microsoft"] = null;
      try {
        const loaded = await fetchAuthConfig();
        microsoft = loaded.microsoft ?? null;
        setConfig(loaded);
      } catch (err) {
        setConfigError(err instanceof Error ? err.message : String(err));
      }
      // Microsoft has just sent the browser back: finish that sign-in instead of looking for a session.
      if (microsoft && isMicrosoftReturn()) {
        try {
          const done = await finishMicrosoftSignIn(microsoft);
          queries.clear();
          setNotice(null);
          adopt(done.session);
          window.location.hash = done.returnTo || "";
          return;
        } catch (err) {
          setNotice(microsoftErrorMessage(err instanceof Error ? err.message : String(err)));
        }
      }
      await refresh();
    };
    void start().finally(() => setLoading(false));
  }, [refresh, adopt, queries]);

  // Clicks and key presses count as activity; polling doesn't.
  useEffect(() => {
    const onActivity = () => noteInteraction();
    window.addEventListener("pointerdown", onActivity);
    window.addEventListener("keydown", onActivity);
    return () => {
      window.removeEventListener("pointerdown", onActivity);
      window.removeEventListener("keydown", onActivity);
    };
  }, []);

  // Any request that finds the session gone signs the console out.
  useEffect(() => {
    const onEnded = (event: Event) => {
      if (!userRef.current) return;
      const code = (event as CustomEvent<string>).detail;
      setNotice(code === "SESSION_EXPIRED" ? "Your session expired. Sign in again." : "You were signed out.");
      queries.clear();
      adopt(null);
    };
    window.addEventListener(SESSION_ENDED_EVENT, onEnded);
    return () => window.removeEventListener(SESSION_ENDED_EVENT, onEnded);
  }, [adopt, queries]);

  useEffect(() => {
    if (!user) return;
    const tick = window.setInterval(() => setNow(Date.now()), 1_000);
    const poll = window.setInterval(() => void refresh(), REFRESH_EVERY_MS);
    return () => {
      window.clearInterval(tick);
      window.clearInterval(poll);
    };
  }, [user, refresh]);

  const idleLeftMs = user ? new Date(user.idle_expires_at).getTime() - now : Infinity;
  useEffect(() => {
    // At the idle limit, ask the API: it ends the session and says so.
    if (user && idleLeftMs <= 0) void refresh();
  }, [user, idleLeftMs, refresh]);

  const signIn = useCallback(
    async (email: string, password: string) => {
      const result = await passwordLogin(email, password);
      if (!result.session) return result.change_password_token;
      queries.clear();
      setNotice(null);
      adopt(result.session);
      return null;
    },
    [adopt, queries],
  );

  const startMicrosoft = useCallback(async () => {
    if (!config?.microsoft) throw new Error("Microsoft sign-in isn't set up.");
    await startMicrosoftSignIn(config.microsoft);
  }, [config]);

  const changePassword = useCallback(
    async (current: string, next: string) => {
      adopt(await apiChangePassword(current, next));
    },
    [adopt],
  );

  const signOut = useCallback(async () => {
    let logoutUrl: string | null = null;
    try {
      logoutUrl = await apiSignOut();
    } finally {
      queries.clear();
      setNotice("You signed out.");
      adopt(null);
    }
    // Only an https link from the backend: never a script or another scheme.
    if (logoutUrl && /^https:\/\//i.test(logoutUrl)) window.location.assign(logoutUrl);
  }, [adopt, queries]);

  const withFreshSignIn = useCallback(
    async <T,>(action: () => Promise<T>): Promise<T> => {
      try {
        return await action();
      } catch (err) {
        if (!(err instanceof ApiError) || err.code !== "STEP_UP_REQUIRED") throw err;
        const entra = userRef.current?.provider === "entra";
        const minutes = userRef.current?.step_up_minutes ?? 15;
        const confirmed = await ask({
          title: "Confirm it's you",
          body: entra
            ? `This needs a sign-in from the last ${minutes} minutes. You'll sign in with Microsoft again, then come back here to finish.`
            : `This needs a sign-in from the last ${minutes} minutes. Enter your password to continue as ${userRef.current?.email ?? "yourself"}.`,
          secret: entra ? undefined : "Password",
          ok: entra ? "Sign in again" : "Confirm",
        });
        if (confirmed === null) throw new ApiError("Confirming your identity was cancelled", "STEP_UP_CANCELLED", 401);
        if (entra) {
          // Microsoft signs the person in again and brings them back to this page; they then redo the step.
          if (!config?.microsoft) throw new ApiError("Microsoft sign-in isn't set up", "STEP_UP_REDIRECT", 401);
          await startMicrosoftSignIn(config.microsoft, { stepUp: true });
          throw new ApiError("Signing in again with Microsoft", "STEP_UP_REDIRECT", 401);
        }
        adopt(await confirmPassword(confirmed));
        return action();
      }
    },
    [adopt, ask, config],
  );

  const roles = user?.roles ?? [];
  const has = (...wanted: Role[]) => wanted.some((r) => roles.includes(r));
  const value: Session = {
    config,
    configError,
    user,
    loading,
    notice,
    can: {
      manage: has("Admin", "Operator"),
      // Who approves is the server's setting (APPROVAL_ROLES).
      approve: !!user?.can_approve,
      stop: has("Admin", "Operator", "OnCall", "SecOps"),
      admin: has("Admin"),
    },
    signIn,
    startMicrosoft,
    changePassword,
    signOut,
    withFreshSignIn,
  };

  const seconds = Math.max(0, Math.ceil(idleLeftMs / 1000));
  return (
    <SessionContext.Provider value={value}>
      {children}
      {user && idleLeftMs > 0 && idleLeftMs < WARN_BEFORE_MS && (
        <div className="idle banner banner--warn" role="alert">
          <Icon name="alert" size={18} />
          <div className="banner__body">
            <b>Still there?</b>
            <br />
            You'll be signed out in {seconds >= 60 ? `1 minute ${seconds - 60} seconds` : `${seconds} seconds`} because nothing
            has happened for a while.
            <div className="row" style={{ marginTop: 8 }}>
              <button
                className="btn btn--sm"
                onClick={() => {
                  noteInteraction();
                  void refresh();
                }}
              >
                Stay signed in
              </button>
            </div>
          </div>
        </div>
      )}
    </SessionContext.Provider>
  );
}

export function useSession(): Session {
  const found = useContext(SessionContext);
  if (!found) throw new Error("useSession must be used inside SessionProvider");
  return found;
}
