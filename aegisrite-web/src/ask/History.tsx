/* Ask Aegis's history, as in other AI assistants: your conversations with this application, newest first, grouped
   by day, with search, rename and delete. Only your own (the backend sees to it); renaming and deleting are
   audited there. */

import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, del, patch, qs } from "../api/client";
import { rel } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

export interface Summary {
  id: string;
  environment: string;
  mode: "operate" | "map_setup";
  title: string;
  updated_at: string;
}

const DAY = 86_400_000;
export const GROUPS = ["Today", "Yesterday", "Previous 7 days", "Previous 30 days", "Older"] as const;
export type Group = (typeof GROUPS)[number];

/** Which group a conversation last used at `at` falls in, by calendar day where the person is. */
export function groupOf(at: Date, now: Date): Group {
  const start = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const t = at.getTime();
  if (t >= start) return "Today";
  if (t >= start - DAY) return "Yesterday";
  if (t >= start - 7 * DAY) return "Previous 7 days";
  if (t >= start - 30 * DAY) return "Previous 30 days";
  return "Older";
}

/** The conversations in their groups, in order, leaving out empty groups. */
export function grouped<T extends { updated_at: string }>(items: T[], now: Date): [Group, T[]][] {
  const by = new Map<Group, T[]>();
  for (const item of items) {
    const g = groupOf(new Date(item.updated_at), now);
    by.set(g, [...(by.get(g) ?? []), item]);
  }
  return GROUPS.filter((g) => by.has(g)).map((g) => [g, by.get(g)!]);
}

export function History({
  product,
  environment,
  mode,
  current,
  onOpen,
  onGone,
}: {
  product: string;
  environment: string;
  mode: Summary["mode"];
  current: string | null;
  /** Open one: in this environment, or switching to its own. */
  onOpen: (c: Summary) => void;
  /** The open one was deleted. */
  onGone: () => void;
}) {
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [typed, setTyped] = useState("");
  const [q, setQ] = useState("");
  const [renaming, setRenaming] = useState<string | null>(null);
  const [title, setTitle] = useState("");
  const search = useRef<HTMLInputElement>(null);

  // Searched a moment after typing stops.
  useEffect(() => {
    const t = window.setTimeout(() => setQ(typed.trim()), 250);
    return () => window.clearTimeout(t);
  }, [typed]);
  useEffect(() => search.current?.focus(), []);

  const list = useQuery({
    queryKey: ["ask", product, mode, "history", q],
    queryFn: () => api<Summary[]>(`/api/v1/ask${qs({ product, mode, q: q || undefined, limit: 200 })}`),
  });
  const refresh = () => void queries.invalidateQueries({ queryKey: ["ask", product, mode] });

  const rename = async (c: Summary) => {
    const next = title.trim();
    setRenaming(null);
    if (!next || next === c.title) return;
    try {
      await patch(`/api/v1/ask/${c.id}`, { title: next });
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh();
    }
  };
  const remove = async (c: Summary) => {
    const ok = await ask({
      title: `Delete "${c.title.slice(0, 60)}"?`,
      body: "The conversation and its messages go for good. The audit ledger keeps only that it was deleted.",
      ok: "Delete",
      tone: "bad",
    });
    if (ok === null) return;
    try {
      await del(`/api/v1/ask/${c.id}`);
      toast("Conversation deleted.", "ok");
      if (c.id === current) onGone();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      refresh();
    }
  };

  const groups = grouped(list.data ?? [], new Date());
  return (
    <div className="history">
      <input
        ref={search}
        className="ctl"
        type="search"
        placeholder="Search your conversations"
        aria-label="Search your conversations"
        value={typed}
        maxLength={100}
        onChange={(e) => setTyped(e.target.value)}
      />
      {list.isError ? (
        <p className="msg__error">{list.error instanceof Error ? list.error.message : String(list.error)}</p>
      ) : !list.data ? (
        <p className="hint">Loading your conversations…</p>
      ) : !list.data.length ? (
        <p className="hint">{q ? `Nothing matches "${q}".` : "No conversations yet. Ask something to start one."}</p>
      ) : (
        groups.map(([group, items]) => (
          <section key={group} className="history__group">
            <h5>{group}</h5>
            <ul>
              {items.map((c) => (
                <li key={c.id} className={`history__item ${c.id === current ? "is-on" : ""}`}>
                  {renaming === c.id ? (
                    <input
                      className="ctl"
                      autoFocus
                      aria-label="New title"
                      value={title}
                      maxLength={120}
                      onChange={(e) => setTitle(e.target.value)}
                      onBlur={() => void rename(c)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter") void rename(c);
                        else if (e.key === "Escape") setRenaming(null);
                      }}
                    />
                  ) : (
                    <button className="history__open" onClick={() => onOpen(c)} title={c.title}>
                      <span className="history__title">{c.title}</span>
                      <span className="history__meta">
                        {c.environment === environment ? "" : `${c.environment} · `}
                        {rel(c.updated_at)}
                      </span>
                    </button>
                  )}
                  {renaming !== c.id && (
                    <span className="history__actions">
                      <button
                        className="btn btn--ghost btn--sm"
                        onClick={() => {
                          setTitle(c.title);
                          setRenaming(c.id);
                        }}
                      >
                        Rename
                      </button>
                      <button className="btn btn--ghost btn--sm" onClick={() => void remove(c)}>
                        Delete
                      </button>
                    </span>
                  )}
                </li>
              ))}
            </ul>
          </section>
        ))
      )}
    </div>
  );
}
