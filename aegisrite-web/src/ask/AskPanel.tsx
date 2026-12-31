/* Ask Aegis (the prototype's askPanel): the Assistant agent, answers about Aegis and one environment,
   read-only, showing what it looked at and writing its answer as it goes (POST /api/v1/ask/stream, one event per
   line). In the map editor it is also a setup assistant for
   Admins: it proposes draft changes the Admin applies with a click. It never saves; the Admin reviews, tests and
   saves. Conversations are the person's own and kept by the backend; History finds, renames and deletes them. */

import { useEffect, useRef, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { api, ApiError, post, stream } from "../api/client";
import { useHere, useScope } from "../console";
import { useSession } from "../session";
import { Icon } from "../ui/kit";
import { useOverlays } from "../ui/overlays";
import { useAsk } from "./context";
import { ASK_WIDTH, widest } from "./context";
import { History, type Summary } from "./History";
import { Typed } from "./Typed";

type Mode = "operate" | "map_setup";
interface Proposal {
  label: string;
  changes: unknown[];
  summary: string[];
  left_out?: string[];
  applied_by?: string;
  applied_at?: string;
}
interface StoredMessage {
  seq: number;
  role: "person" | "agent";
  text: string;
  tools: { tool: string; arguments: Record<string, unknown>; summary?: string }[];
  proposals: Proposal[];
  created_at: string;
}
interface Conversation {
  id: string;
  product: string;
  environment: string;
  mode: Mode;
  title: string;
  updated_at: string;
  messages: StoredMessage[];
}
/** A message as the panel shows it: a stored one, or the answer still streaming in. */
interface Shown {
  seq: number | null;
  role: "person" | "agent";
  text: string;
  steps: [string, string][];
  proposals: Proposal[];
  notes: string[];
  error: boolean;
  // What the service says it is doing now (a `status` event: "Looking up 2 things together", "Still thinking
  // it over (24 s)"), shown until the answer starts to come. Not kept: a stored answer has none.
  status: string;
  // The model ran out of time: the answer is made from the lookups so far (`partial: true` on the answer event).
  partial: boolean;
  // Streaming in now: shown at a reading pace (Typed).
  live?: boolean;
}

/** Said above an answer the service marked `partial`. */
export const PARTIAL_NOTICE = "Partial answer: the model ran out of time; based on the lookups so far";

/** The shown answer after one more event of the stream (POST /api/v1/ask/stream, one event per line). */
export function applyEvent(a: Shown, e: Record<string, unknown>): Shown {
  switch (e.type) {
    case "status":
      return { ...a, status: String(e.text ?? "") };
    case "tool":
      return { ...a, steps: [...a.steps, ["tool", String(e.tool)]] };
    case "result":
      return { ...a, steps: [...a.steps, ["found", firstLine(String(e.summary ?? ""))]] };
    // The answer as the model writes it; the "answer" event then gives it whole, masked.
    case "delta":
      return { ...a, text: a.text + String(e.text ?? "") };
    case "answer":
      return {
        ...a,
        text: String(e.text),
        proposals: (e.proposals as Proposal[] | undefined) ?? [],
        notes: (e.notes as string[] | undefined) ?? [],
        partial: e.partial === true,
        status: "",
      };
    case "error":
      return { ...a, text: String(e.text), error: true, status: "" };
    default:
      return a;
  }
}

const IDEAS: Record<Mode, (env: string) => string[]> = {
  operate: (env) => ["What is waiting for approval?", "Show open incidents", "What is new in the logs?", `How healthy is ${env}?`],
  map_setup: () => ["Help me draw this map", "Where do the unplaced log names belong?", "How do I connect Loki?", "Why can't I save?"],
};
const firstLine = (s: string) => s.split("\n").find((l) => l.trim())?.replace(/^[-\s]+/, "") ?? "";

function shownOf(m: StoredMessage): Shown {
  return {
    seq: m.seq,
    role: m.role,
    text: m.text,
    steps: m.tools.flatMap((t): [string, string][] => [["tool", t.tool], ...(t.summary ? [["found", firstLine(t.summary)] as [string, string]] : [])]),
    proposals: m.proposals,
    notes: [],
    error: false,
    status: "",
    partial: false,
  };
}

/** Drag the panel's left edge to make it wider or narrower; arrow keys too, and a double click puts it back. */
function Resize({ width, setWidth }: { width: number; setWidth: (width: number) => void }) {
  const drag = (start: React.PointerEvent<HTMLDivElement>) => {
    start.preventDefault();
    const handle = start.currentTarget;
    handle.setPointerCapture(start.pointerId);
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    const move = (e: PointerEvent) => setWidth(window.innerWidth - e.clientX);
    const stop = () => {
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", stop);
      handle.removeEventListener("pointercancel", stop);
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", stop);
    handle.addEventListener("pointercancel", stop);
  };
  return (
    <div
      className="ask__resize"
      role="separator"
      aria-orientation="vertical"
      aria-label="Resize Ask Aegis"
      aria-valuenow={width}
      aria-valuemin={ASK_WIDTH.min}
      aria-valuemax={widest(window.innerWidth)}
      tabIndex={0}
      title="Drag to resize; double-click to reset"
      onPointerDown={drag}
      onDoubleClick={() => setWidth(ASK_WIDTH.start)}
      onKeyDown={(e) => {
        if (e.key === "ArrowLeft") setWidth(width + 40);
        else if (e.key === "ArrowRight") setWidth(width - 40);
      }}
    />
  );
}

export function AskPanel() {
  const { product, env } = useHere();
  const { can } = useSession();
  const { open, setOpen, mapSetup, width, setWidth } = useAsk();
  const { toast } = useOverlays();
  const queries = useQueryClient();
  const mode: Mode = mapSetup && can.admin ? "map_setup" : "operate";
  const [current, setCurrent] = useState<string | null>(null);
  const [messages, setMessages] = useState<Shown[]>([]);
  const [busy, setBusy] = useState(false);
  const [q, setQ] = useState("");
  const [history, setHistory] = useState(false);
  const { goTo } = useScope();
  // A conversation of another environment, opened once the console has switched to it.
  const pending = useRef<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const body = useRef<HTMLDivElement>(null);

  // The history's queries start with this, so a new answer refreshes them.
  const listKey = ["ask", product.key, mode];

  // Another environment or mode is another conversation; one picked in History opens once switched to.
  useEffect(() => {
    setCurrent(null);
    setMessages([]);
    const opening = pending.current;
    pending.current = null;
    if (opening) load(opening).catch((err: unknown) => toast(err instanceof Error ? err.message : String(err), "bad"));
  }, [product.key, env.key, mode]);
  useEffect(() => {
    if (open) input.current?.focus();
  }, [open]);
  useEffect(() => {
    body.current?.scrollTo({ top: body.current.scrollHeight });
  }, [messages]);

  const load = async (id: string) => {
    const c = await api<Conversation>(`/api/v1/ask/${id}`);
    setCurrent(c.id);
    setMessages(c.messages.map(shownOf));
  };
  const choose = (id: string) => {
    if (!id) {
      setCurrent(null);
      setMessages([]);
      return;
    }
    load(id).catch((err: unknown) => toast(err instanceof Error ? err.message : String(err), "bad"));
  };
  const openFromHistory = (c: Summary) => {
    setHistory(false);
    if (c.environment === env.key) choose(c.id);
    else {
      pending.current = c.id;
      goTo(product.key, c.environment);
    }
  };

  const send = async (question: string) => {
    const text = question.trim();
    if (!text || busy) return;
    setQ("");
    setBusy(true);
    const answer: Shown = { seq: null, role: "agent", text: "", steps: [], proposals: [], notes: [], error: false, status: "", partial: false, live: true };
    setMessages((m) => [...m, { seq: null, role: "person", text, steps: [], proposals: [], notes: [], error: false, status: "", partial: false }, answer]);
    const update = (change: (a: Shown) => Shown) => setMessages((m) => [...m.slice(0, -1), change(m[m.length - 1] ?? answer)]);
    let id = current;
    let partial = false;
    try {
      await stream("/api/v1/ask/stream", { question: text, product: product.key, environment: env.key, mode, ...(current ? { conversation_id: current } : {}) }, (e) => {
        if (e.type === "conversation") id = String(e.id);
        else {
          if (e.type === "answer") partial = e.partial === true;
          update((a) => applyEvent(a, e));
        }
      });
      // The stored conversation numbers each message, which applying a proposal needs.
      if (id) {
        setCurrent(id);
        const stored = await load(id).then(
          () => true,
          (err: unknown) => {
            toast(`The answer is shown, but the conversation couldn't be read back: ${err instanceof Error ? err.message : String(err)}`, "warn");
            return false;
          },
        );
        // The stored answer does not say it was partial; this one is still marked.
        if (stored && partial) setMessages((m) => m.map((x, i) => (i === m.length - 1 && x.role === "agent" ? { ...x, partial: true } : x)));
      }
    } catch (err) {
      update((a) => ({ ...a, text: err instanceof Error ? err.message : String(err), error: true }));
      if (err instanceof ApiError && err.code === "CONVERSATION_NOT_FOUND") setCurrent(null);
    } finally {
      setBusy(false);
      void queries.invalidateQueries({ queryKey: listKey });
    }
  };

  const apply = async (m: Shown, n: number) => {
    if (!current || m.seq === null) return;
    if (!mapSetup) {
      toast("Open the map editor to apply this.", "warn");
      return;
    }
    try {
      await post(`/api/v1/ask/${current}/messages/${m.seq}/proposals/${n}:apply`);
      await mapSetup.reload();
      await load(current);
      toast("Applied to the draft. Review it, test the yellow boxes, then save.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    }
  };

  if (!open)
    return (
      <button className="fab" onClick={() => setOpen(true)}>
        <Icon name="sparkles" /> {mode === "map_setup" ? "Ask Aegis to help set up" : "Ask Aegis"}
      </button>
    );

  return (
    <aside className="ask" aria-label="Ask Aegis" style={{ width: `min(${width}px, 100vw)` }}>
      <Resize width={width} setWidth={setWidth} />
      <div className="ask__head">
        <Icon name="sparkles" />
        <b>Ask Aegis</b>
        <span className="eyebrow" style={{ overflow: "hidden", textOverflow: "ellipsis" }}>
          · {env.key}
          {mode === "map_setup" ? " · map setup" : ""}
        </span>
        <span className="spacer" />
        <button
          className={`btn btn--ghost btn--sm ${history ? "is-on" : ""}`}
          title="Your conversations"
          aria-pressed={history}
          onClick={() => setHistory((h) => !h)}
          disabled={busy}
        >
          <Icon name="history" /> History
        </button>
        <button
          className="btn btn--ghost btn--sm"
          title="New conversation"
          onClick={() => {
            setHistory(false);
            choose("");
          }}
          disabled={busy}
        >
          New
        </button>
        <button className="btn btn--ghost btn--sm" onClick={() => setOpen(false)} aria-label="Close">
          <Icon name="x" />
        </button>
      </div>
      <div className="ask__body" ref={body}>
        {history && (
          <History
            product={product.key}
            environment={env.key}
            mode={mode}
            current={current}
            onOpen={openFromHistory}
            onGone={() => choose("")}
          />
        )}
        {!history && !messages.length && (
          <>
            <p className="hint">
              {mode === "map_setup"
                ? "Ask how to set something up, or let Aegis propose boxes, connections and where log names belong. Proposals go into your draft; nothing is saved until you save."
                : "Ask anything about Aegis or this application: what is happening, how to use Aegis, how far it is set up, its rules and actions, or what to do next. Aegis looks things up read-only, shows you what it looked at, and never runs anything."}
            </p>
            <div className="row">
              {IDEAS[mode](env.key).map((idea) => (
                <button key={idea} className="btn btn--sm" onClick={() => void send(idea)} disabled={busy}>
                  {idea}
                </button>
              ))}
            </div>
          </>
        )}
        {!history &&
          messages.map((m, i) =>
          m.role === "person" ? (
            <div key={i} className="msg msg--person">
              {m.text}
            </div>
          ) : (
            <div key={i} className="msg msg--agent">
              {!!m.steps.length && (
                <ul className="steps">
                  {m.steps.map(([k, v], j) => (
                    <li key={j}>
                      <b>{k}</b> {v}
                    </li>
                  ))}
                </ul>
              )}
              {m.partial && (
                <div className="banner banner--warn" role="note" style={{ margin: "6px 0" }}>
                  <Icon name="alert" size={18} />
                  <div className="banner__body">{PARTIAL_NOTICE}</div>
                </div>
              )}
              {m.text ? (
                <Typed text={m.text} live={!!m.live && !m.error} error={m.error} />
              ) : (
                <p className="hint" role="status">
                  <Icon name="sparkles" size={12} /> {m.status || "looking into it"}…
                </p>
              )}
              {m.notes.map((n) => (
                <p key={n} className="hint">
                  {n}
                </p>
              ))}
              {m.proposals.map((p, n) => (
                <div key={n} className="inset" style={{ marginTop: 8 }}>
                  {!!p.summary.length && (
                    <ul className="bul small">
                      {p.summary.map((s) => (
                        <li key={s}>{s}</li>
                      ))}
                    </ul>
                  )}
                  {p.left_out?.map((s) => (
                    <p key={s} className="hint">
                      Left out: {s}
                    </p>
                  ))}
                  {p.applied_at ? (
                    <p className="hint">
                      <Icon name="check" size={12} /> Applied to the draft
                    </p>
                  ) : (
                    <div className="row">
                      <button className="btn btn--sm btn--primary" onClick={() => void apply(m, n)} disabled={busy || m.seq === null}>
                        <Icon name="check" /> {p.label}
                      </button>
                      <span className="hint">goes into the draft</span>
                    </div>
                  )}
                </div>
              ))}
            </div>
          ),
        )}
      </div>
      <form
        className="ask__foot"
        onSubmit={(e) => {
          e.preventDefault();
          void send(q);
        }}
      >
        <input
          ref={input}
          className="ctl"
          value={q}
          maxLength={1000}
          onChange={(e) => setQ(e.target.value)}
          placeholder={mode === "map_setup" ? "Ask about setting up this map…" : `Ask about Aegis or ${env.key}…`}
          disabled={busy}
        />
        <button className="btn btn--primary" type="submit" disabled={busy || !q.trim()} aria-label="Send">
          <Icon name="send" />
        </button>
      </form>
    </aside>
  );
}
