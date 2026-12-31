/* The Admin's draft of an environment's map, as the editor holds it. Every change shows at once and is written to
   the backend in order, each with the draft's latest revision; what the backend answers (checks, blockers, what saving
   changes, readiness) replaces what the editor guessed. If someone else changed the draft meanwhile, it reloads. */

import { useCallback, useRef, useState } from "react";
import { ApiError } from "../api/client";
import {
  clearSecret,
  discardDraft,
  documentOf,
  fetchDraft,
  saveDraft,
  setSecret,
  startDraft,
  testComponent,
  writeDraft,
  type DraftRead,
  type MapDocument,
  type MapRead,
  type TestRead,
} from "../api/maps";

export interface DraftEditor {
  draft: DraftRead | null;
  doc: MapDocument | null;
  busy: boolean;
  error: string | null;
  open: (hasDraft: boolean) => Promise<void>;
  commit: (next: MapDocument) => void;
  secret: (component: string, field: string, value: string | null) => Promise<void>;
  test: (component: string) => Promise<TestRead | null>;
  save: (reason: string) => Promise<MapRead>;
  discard: () => Promise<void>;
  close: () => void;
  /** Re-read the draft (after Ask Aegis applied a proposal to it). */
  reload: () => Promise<void>;
}

export function useDraft(product: string, env: string, onError: (message: string) => void): DraftEditor {
  const [draft, setDraft] = useState<DraftRead | null>(null);
  const [doc, setDoc] = useState<MapDocument | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const revision = useRef(0);
  const queue = useRef<Promise<unknown>>(Promise.resolve());
  const waiting = useRef(0);

  const adopt = useCallback((d: DraftRead, syncDoc: boolean) => {
    revision.current = d.revision;
    setDraft(d);
    if (syncDoc) setDoc(documentOf(d));
  }, []);

  /** Runs `step` after every earlier write; adopts what it answers. */
  const enqueue = useCallback(
    <T,>(step: () => Promise<T>): Promise<T> => {
      waiting.current += 1;
      setBusy(true);
      const run = queue.current.then(step).finally(() => {
        waiting.current -= 1;
        if (!waiting.current) setBusy(false);
      });
      queue.current = run.catch(() => undefined);
      return run;
    },
    [],
  );

  const reload = useCallback(async () => {
    adopt(await fetchDraft(product, env), true);
  }, [adopt, env, product]);

  const failed = useCallback(
    async (err: unknown) => {
      const message = err instanceof Error ? err.message : String(err);
      onError(message);
      setError(message);
      if (err instanceof ApiError && err.code === "DRAFT_CHANGED") await reload();
    },
    [onError, reload],
  );

  const open = useCallback(
    async (hasDraft: boolean) => {
      setError(null);
      adopt(hasDraft ? await fetchDraft(product, env) : await startDraft(product, env), true);
    },
    [adopt, env, product],
  );

  const commit = useCallback(
    (next: MapDocument) => {
      setDoc(next);
      void enqueue(async () => {
        const d = await writeDraft(product, env, revision.current, next);
        // Only take the backend's document when no later edit is on its way.
        adopt(d, waiting.current <= 1);
        setError(null);
      }).catch(failed);
    },
    [adopt, enqueue, env, failed, product],
  );

  const secret = useCallback(
    (component: string, field: string, value: string | null) =>
      enqueue(async () => adopt(await (value === null ? clearSecret(product, env, component, field) : setSecret(product, env, component, field, value)), false)).catch(failed),
    [adopt, enqueue, env, failed, product],
  );

  const test = useCallback(
    (component: string) =>
      enqueue(async () => {
        const outcome = await testComponent(product, env, component);
        adopt(outcome.draft, false);
        return outcome.test;
      }).catch(async (err) => {
        await failed(err);
        return null;
      }),
    [adopt, enqueue, env, failed, product],
  );

  const close = useCallback(() => {
    setDraft(null);
    setDoc(null);
    setError(null);
  }, []);

  const save = useCallback(
    (reason: string) =>
      enqueue(async () => {
        const saved = await saveDraft(product, env, reason);
        close();
        return saved;
      }),
    [close, enqueue, env, product],
  );

  const discard = useCallback(
    () =>
      enqueue(async () => {
        await discardDraft(product, env);
        close();
      }),
    [close, enqueue, env, product],
  );

  return { draft, doc, busy, error, open, commit, secret, test, save, discard, close, reload };
}
