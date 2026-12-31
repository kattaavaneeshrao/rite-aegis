import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

// The stream's events as the service sends them (backend/app/ask/turn.py): status, tool, result, delta, answer
// (with "partial": true when the model ran out of time), error.
type Event = Record<string, unknown>;
type Streamer = (onEvent: (e: Event) => void) => Promise<void>;
let streamer: Streamer = async () => {};
const stored = vi.fn();
const toast = vi.fn();

vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  stream: (_endpoint: string, _body: unknown, onEvent: (e: Event) => void) => streamer(onEvent),
  api: (endpoint: string) => stored(endpoint),
  post: vi.fn(),
}));
vi.mock("../console", () => ({
  useHere: () => ({ product: { key: "RITESYNC", name: "RiteSync" }, env: { key: "LOCAL_STACK" } }),
  useScope: () => ({ goTo: vi.fn() }),
}));
vi.mock("../session", () => ({ useSession: () => ({ can: { admin: true } }) }));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ toast }) }));
vi.mock("./context", () => ({
  useAsk: () => ({ open: true, setOpen: vi.fn(), mapSetup: null, width: 420, setWidth: vi.fn() }),
  ASK_WIDTH: { min: 320, start: 420, share: 0.5 },
  widest: () => 960,
}));
// The typing pace is Typed's own tests' business; here the text is shown as it arrives.
vi.mock("./Typed", () => ({ Typed: ({ text }: { text: string }) => <div data-testid="answer">{text}</div> }));

import { applyEvent, PARTIAL_NOTICE } from "./AskPanel";
import { AskPanel } from "./AskPanel";

const blank = { seq: null, role: "agent" as const, text: "", steps: [], proposals: [], notes: [], error: false, status: "", partial: false, live: true };

describe("applyEvent", () => {
  it("keeps the latest status", () => {
    const one = applyEvent(blank, { type: "status", text: "Looking up 2 things together" });
    expect(one.status).toBe("Looking up 2 things together");
    expect(applyEvent(one, { type: "status", text: "Still thinking it over (24 s)" }).status).toBe("Still thinking it over (24 s)");
  });

  it("lists lookups as steps and ignores events it does not know", () => {
    const shown = applyEvent(applyEvent(blank, { type: "tool", tool: "open_incidents", arguments: {} }), {
      type: "result",
      tool: "open_incidents",
      summary: "- INC-1 F01 HIGH\n- INC-2",
    });
    expect(shown.steps).toEqual([["tool", "open_incidents"], ["found", "INC-1 F01 HIGH"]]);
    expect(applyEvent(shown, { type: "conversation", id: "c1" })).toBe(shown);
  });

  it("marks only an answer that says partial: true, and drops the status", () => {
    const working = applyEvent(blank, { type: "status", text: "Writing the answer" });
    const partial = applyEvent(working, { type: "answer", text: "What I found", tools: [], partial: true });
    expect(partial).toMatchObject({ text: "What I found", partial: true, status: "" });
    expect(applyEvent(working, { type: "answer", text: "Whole", tools: [] }).partial).toBe(false);
    expect(applyEvent(working, { type: "answer", text: "Whole", tools: [], partial: false }).partial).toBe(false);
  });

  it("shows an error as an error and drops the status", () => {
    const failed = applyEvent(applyEvent(blank, { type: "status", text: "Looking into it" }), { type: "error", text: "The model couldn't answer" });
    expect(failed).toMatchObject({ error: true, text: "The model couldn't answer", status: "", partial: false });
  });
});

function panel() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <AskPanel />
    </QueryClientProvider>,
  );
}

async function ask(question: string) {
  fireEvent.change(screen.getByPlaceholderText(/Ask about Aegis or LOCAL_STACK/), { target: { value: question } });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Send" }));
  });
}

/** A stream that stops after each batch until `release` is called, so the panel can be looked at in between. */
function paused(batches: Event[][]) {
  const gates: (() => void)[] = [];
  const run: Streamer = async (onEvent) => {
    for (const [n, batch] of batches.entries()) {
      for (const e of batch) onEvent(e);
      if (n < batches.length - 1) await new Promise<void>((resolve) => gates.push(resolve));
    }
  };
  return { run, release: () => gates.shift()?.() };
}

const conversation = (answer: string) => ({
  id: "c1",
  product: "RITESYNC",
  environment: "LOCAL_STACK",
  mode: "operate",
  title: "Question",
  updated_at: "2026-10-31T10:00:00Z",
  messages: [
    { seq: 1, role: "person", text: "Last three incidents, any agents paused?", tools: [], proposals: [], created_at: "2026-10-31T10:00:00Z" },
    { seq: 2, role: "agent", text: answer, tools: [], proposals: [], created_at: "2026-10-31T10:00:30Z" },
  ],
});

beforeAll(() => {
  // jsdom has no scrolling; the panel scrolls to the newest message.
  Element.prototype.scrollTo = vi.fn() as unknown as typeof Element.prototype.scrollTo;
});

beforeEach(() => {
  streamer = async () => {};
  stored.mockReset();
  toast.mockClear();
});

describe("Ask Aegis's progress", () => {
  it("shows what the service says it is doing, until the answer starts", async () => {
    const run = paused([
      [{ type: "conversation", id: "c1" }, { type: "status", text: "Looking into it" }],
      [{ type: "tool", tool: "recent_incidents", arguments: {} }, { type: "tool", tool: "agents_status", arguments: {} }, { type: "status", text: "Looking up 2 things together" }],
      [{ type: "result", tool: "recent_incidents", summary: "- INC-3 F01" }, { type: "status", text: "Still thinking it over (24 s)" }],
      [{ type: "status", text: "Writing the answer" }],
      [{ type: "delta", text: "Three incidents, " }],
      [{ type: "answer", text: "Three incidents, no agent is paused.", tools: ["recent_incidents", "agents_status"] }],
    ]);
    streamer = run.run;
    stored.mockResolvedValue(conversation("Three incidents, no agent is paused."));
    panel();
    await ask("Last three incidents, any agents paused?");

    expect(screen.getByRole("status").textContent).toContain("Looking into it");
    await act(async () => run.release());
    expect(screen.getByRole("status").textContent).toContain("Looking up 2 things together");
    expect(screen.getByText("recent_incidents")).toBeTruthy();
    expect(screen.getByText("agents_status")).toBeTruthy();
    await act(async () => run.release());
    expect(screen.getByRole("status").textContent).toContain("Still thinking it over (24 s)");
    expect(screen.getByText("INC-3 F01")).toBeTruthy();
    await act(async () => run.release());
    expect(screen.getByRole("status").textContent).toContain("Writing the answer");
    await act(async () => run.release());
    // Once the answer is coming in, the status line gives way to it.
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByTestId("answer").textContent).toBe("Three incidents, ");
    await act(async () => run.release());
    await waitFor(() => expect(screen.getByTestId("answer").textContent).toBe("Three incidents, no agent is paused."));
    expect(screen.queryByText(PARTIAL_NOTICE)).toBeNull();
    expect(screen.queryByRole("note")).toBeNull();
  });

  it("says 'looking into it' before any status has come", async () => {
    const run = paused([[{ type: "conversation", id: "c1" }], [{ type: "answer", text: "Done", tools: [] }]]);
    streamer = run.run;
    stored.mockResolvedValue(conversation("Done"));
    panel();
    await ask("Anything new?");
    expect(screen.getByRole("status").textContent).toContain("looking into it");
    await act(async () => run.release());
    await waitFor(() => expect(screen.getByTestId("answer").textContent).toBe("Done"));
  });
});

describe("a partial answer", () => {
  const found = "I couldn't write the whole answer in time (the model was too slow), so this is what I found.\n\n**recent_incidents**\n- INC-3 F01 HIGH";

  it("is marked clearly, above the text, and stays marked when the stored conversation replaces it", async () => {
    streamer = async (onEvent) => {
      onEvent({ type: "conversation", id: "c1" });
      onEvent({ type: "status", text: "Writing the answer" });
      onEvent({ type: "answer", text: found, tools: ["recent_incidents"], partial: true });
    };
    // The service stores the text, not the flag.
    stored.mockResolvedValue(conversation(found));
    panel();
    await ask("Last three incidents, any agents paused?");

    await waitFor(() => expect(stored).toHaveBeenCalledWith("/api/v1/ask/c1"));
    const note = await screen.findByRole("note");
    expect(note.textContent).toBe("Partial answer: the model ran out of time; based on the lookups so far");
    expect(note.textContent).toBe(PARTIAL_NOTICE);
    const answer = screen.getByTestId("answer");
    expect(answer.textContent).toBe(found);
    // The notice comes before the answer's text.
    expect(note.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("is marked even when the conversation cannot be read back", async () => {
    streamer = async (onEvent) => {
      onEvent({ type: "conversation", id: "c1" });
      onEvent({ type: "answer", text: found, tools: [], partial: true });
    };
    stored.mockRejectedValue(new Error("offline"));
    panel();
    await ask("Anything?");
    expect((await screen.findByRole("note")).textContent).toBe(PARTIAL_NOTICE);
    expect(screen.getByTestId("answer").textContent).toBe(found);
    expect(toast).toHaveBeenCalledWith(expect.stringContaining("couldn't be read back"), "warn");
  });

  it("is not marked on a whole answer, and only the partial one of two is", async () => {
    streamer = async (onEvent) => {
      onEvent({ type: "conversation", id: "c1" });
      onEvent({ type: "answer", text: "A whole answer.", tools: [], partial: false });
    };
    stored.mockResolvedValue(conversation("A whole answer."));
    panel();
    await ask("First question");
    await waitFor(() => expect(screen.getByTestId("answer").textContent).toBe("A whole answer."));
    expect(screen.queryByRole("note")).toBeNull();

    streamer = async (onEvent) => {
      onEvent({ type: "conversation", id: "c1" });
      onEvent({ type: "answer", text: found, tools: [], partial: true });
    };
    stored.mockResolvedValue({
      ...conversation("A whole answer."),
      messages: [...conversation("A whole answer.").messages, { seq: 3, role: "person", text: "Second", tools: [], proposals: [], created_at: "x" }, { seq: 4, role: "agent", text: found, tools: [], proposals: [], created_at: "x" }],
    });
    await ask("Second question");
    await waitFor(() => expect(screen.getAllByTestId("answer")).toHaveLength(2));
    expect(screen.getAllByRole("note")).toHaveLength(1);
    expect(screen.getAllByTestId("answer")[1]?.textContent).toBe(found);
  });

  it("is not how an error looks: the error shows its text with no partial notice", async () => {
    streamer = async (onEvent) => {
      onEvent({ type: "conversation", id: "c1" });
      onEvent({ type: "status", text: "Looking into it" });
      onEvent({ type: "error", text: "The model couldn't answer: the model was too slow. Nothing was lost: ask again." });
    };
    stored.mockResolvedValue(conversation("The model couldn't answer"));
    panel();
    await ask("Anything?");
    await waitFor(() => expect(screen.getByTestId("answer").textContent).toContain("The model couldn't answer"));
    expect(screen.queryByRole("note")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();
  });
});
