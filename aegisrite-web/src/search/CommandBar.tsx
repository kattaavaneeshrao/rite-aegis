/* The command bar: Ctrl+K (Cmd+K) or the header's search box opens it. One input over a list of grouped results
   (GET /api/v1/search), commands and recent items; arrows move, Enter opens, Esc closes. It is an ARIA combobox
   with a listbox, in a modal dialog that keeps focus inside and gives it back when it closes. */

import "./search.css";
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { useMatch, useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { fetchIncidentApprovals } from "../api/incidents";
import { useScope } from "../console";
import { useSession } from "../session";
import { type BarItem, commandsFor, fetchSearch, itemOfHit, loadRecent, rememberItem } from "./model";

export const OPEN_SEARCH_EVENT = "aegis:open-search";

/** The header's search box: it looks like an input and opens the bar. */
export function SearchTrigger() {
  const mac = typeof navigator !== "undefined" && /mac/i.test(navigator.platform);
  return (
    <button
      type="button"
      className="searchbox"
      aria-haspopup="dialog"
      aria-label="Search Aegis"
      onClick={() => window.dispatchEvent(new Event(OPEN_SEARCH_EVENT))}
    >
      <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
        <circle cx="11" cy="11" r="7" />
        <path d="m20 20-3.5-3.5" />
      </svg>
      <span className="searchbox__ph">Search incidents, apps, people…</span>
      <kbd className="searchbox__key">{mac ? "⌘K" : "Ctrl K"}</kbd>
    </button>
  );
}

function useDebounced<T>(value: T, ms: number): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

export function CommandBar() {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setOpen((o) => !o);
      }
    };
    const onOpen = () => setOpen(true);
    window.addEventListener("keydown", onKey);
    window.addEventListener(OPEN_SEARCH_EVENT, onOpen);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener(OPEN_SEARCH_EVENT, onOpen);
    };
  }, []);
  return open ? <Bar close={() => setOpen(false)} /> : null;
}

function Bar({ close }: { close: () => void }) {
  const navigate = useNavigate();
  const { products, setProduct, goTo } = useScope();
  const { can } = useSession();
  const incidentId = useMatch("/incident/:id")?.params.id;
  const [text, setText] = useState("");
  const [active, setActive] = useState(0);
  const input = useRef<HTMLInputElement>(null);
  const opener = useRef<Element | null>(document.activeElement);
  const listId = useId();
  const term = useDebounced(text.trim(), 180);

  useEffect(() => {
    input.current?.focus();
    const back = opener.current;
    return () => {
      if (back instanceof HTMLElement) back.focus();
    };
  }, []);

  const found = useQuery({ queryKey: ["search", term], queryFn: () => fetchSearch(term), enabled: term.length >= 1, staleTime: 10_000 });
  const approvals = useQuery({
    queryKey: ["incident", incidentId, "approvals"],
    queryFn: () => fetchIncidentApprovals(incidentId ?? ""),
    enabled: !!incidentId,
    staleTime: 10_000,
  });
  const pendingApproval = !!approvals.data?.some((a) => a.state === "pending");

  const rows = useMemo<BarItem[]>(() => {
    const commands = commandsFor(text, { products, incidentId, pendingApproval, canApprove: can.approve });
    if (!text.trim()) return [...loadRecent(), ...commands];
    const results = term === text.trim() ? (found.data ?? []).map(itemOfHit) : [];
    return [...commands, ...results];
  }, [text, term, found.data, products, incidentId, pendingApproval, can.approve]);

  useEffect(() => setActive(0), [rows.length, text]);

  const run = (item: BarItem) => {
    rememberItem(item);
    if (item.scope) {
      if (item.scope.env) goTo(item.scope.product, item.scope.env);
      else setProduct(item.scope.product);
    }
    close();
    navigate(item.to);
  };

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown") {
      e.preventDefault();
      setActive((a) => (rows.length ? (a + 1) % rows.length : 0));
    } else if (e.key === "ArrowUp") {
      e.preventDefault();
      setActive((a) => (rows.length ? (a - 1 + rows.length) % rows.length : 0));
    } else if (e.key === "Enter") {
      e.preventDefault();
      const item = rows[active];
      if (item) run(item);
    } else if (e.key === "Escape") {
      e.preventDefault();
      close();
    } else if (e.key === "Tab") {
      // The input is the bar's one stop: Tab stays in the dialog.
      e.preventDefault();
    }
  };

  useEffect(() => document.getElementById(`${listId}-${active}`)?.scrollIntoView?.({ block: "nearest" }), [active, listId]);

  const searching = term.length >= 1 && (found.isFetching || term !== text.trim());
  const groups: { name: string; start: number; items: BarItem[] }[] = [];
  rows.forEach((item, i) => {
    const last = groups[groups.length - 1];
    if (last && last.name === item.group) last.items.push(item);
    else groups.push({ name: item.group, start: i, items: [item] });
  });

  return (
    <div className="scrim cmdk__scrim" onMouseDown={(e) => e.target === e.currentTarget && close()}>
      <div className="modal cmdk" role="dialog" aria-modal="true" aria-label="Search and commands" onKeyDown={(e) => e.key === "Tab" && e.preventDefault()}>
        <input
          ref={input}
          className="cmdk__input"
          role="combobox"
          aria-expanded="true"
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={rows.length ? `${listId}-${active}` : undefined}
          aria-label="Search incidents, applications, people and commands"
          placeholder="Search, or type a command…"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKeyDown}
          autoComplete="off"
          spellCheck={false}
        />
        <div id={listId} role="listbox" aria-label="Results" className="cmdk__list">
          {groups.map((g) => (
            <div key={g.name} role="group" aria-labelledby={`${listId}-g${g.start}`}>
              <div className="eyebrow cmdk__group" id={`${listId}-g${g.start}`} role="presentation">
                {g.name}
              </div>
              {g.items.map((item, j) => {
                const i = g.start + j;
                return (
                  <div
                    key={item.key}
                    id={`${listId}-${i}`}
                    role="option"
                    aria-selected={i === active}
                    className={`cmdk__row ${i === active ? "is-on" : ""}`}
                    onMouseMove={() => i !== active && setActive(i)}
                    onClick={() => run(item)}
                  >
                    <span className="cmdk__label">{item.label}</span>
                    {item.hint && <span className="cmdk__hint">{item.hint}</span>}
                  </div>
                );
              })}
            </div>
          ))}
          {rows.length === 0 && (
            <div className="cmdk__empty" role="status">
              {found.isError ? "Search is unavailable right now." : searching ? "Searching…" : text.trim() ? "Nothing found." : "Type to search."}
            </div>
          )}
        </div>
        <div className="cmdk__foot" aria-hidden="true">
          <span>↑↓ move</span>
          <span>↵ open</span>
          <span>esc close</span>
        </div>
      </div>
    </div>
  );
}
