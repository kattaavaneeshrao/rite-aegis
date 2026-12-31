import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { LogMappingBody, LogMappingSuggestion, LogSetting } from "../api/catalog";

const fetchLogMapping = vi.fn();
const saveLogMapping = vi.fn();
const suggestLogMapping = vi.fn();
const ask = vi.fn();
const toast = vi.fn();
let admin = true;

vi.mock("../api/catalog", async (original) => ({
  ...(await original<typeof import("../api/catalog")>()),
  fetchLogMapping: (...args: unknown[]) => fetchLogMapping(...args),
  saveLogMapping: (...args: unknown[]) => saveLogMapping(...args),
  suggestLogMapping: (...args: unknown[]) => suggestLogMapping(...args),
}));
vi.mock("../console", () => ({
  useHere: () => ({
    product: { key: "PROBEAPP", name: "ProbeApp", environments: [{ key: "DEV" }, { key: "PROD" }] },
    env: { key: "DEV" },
  }),
}));
vi.mock("../session", () => ({
  useSession: () => ({ can: { admin }, withFreshSignIn: <T,>(action: () => Promise<T>) => action() }),
}));
vi.mock("../ui/overlays", () => ({ useOverlays: () => ({ ask: (...args: unknown[]) => ask(...args), toast }) }));

import { LogMapping } from "./LogSettings";
import { modelOutcome } from "./LogMappingSuggest";

const saved: LogSetting<LogMappingBody> = {
  product: "PROBEAPP",
  body: { fields: { level: { labels: ["severity"] } }, attributes: {}, levels: {} },
  revision: 3,
  updated_by: "jane.doe@rite.digital",
  updated_at: new Date().toISOString(),
};

const suggestion = (over: Partial<LogMappingSuggestion> = {}): LogMappingSuggestion => ({
  body: {
    fields: { level: { labels: ["detected_level"], json: ["level"], regex: "^(?P<value>INFO|ERROR)\\b" }, request_id: { json: ["req"] } },
    attributes: { event: { json: ["event"] } },
    levels: { warning: "warn" },
  },
  lines: 1000,
  formats: { json: 950, plain: 50 },
  fields: [
    { field: "level", filled: 0.98, sources: ["JSON key level"], examples: ["info", "error", "warn", "debug", "fatal", "trace"], note: null, by_model: false },
    { field: "component", filled: 0.5, sources: ["stream label service"], examples: ["api"], note: null, by_model: false },
    { field: "entity", filled: 0.123, sources: ["regex over the line"], examples: ["INV_SUPPLY"], note: "Only load lines name a table", by_model: true },
    { field: "request_id", filled: 0, sources: [], examples: [], note: null, by_model: false },
  ],
  attributes: [{ name: "event", source: "JSON key event", filled: 0.4, examples: ["load.finished"] }],
  unknown_levels: ["notice2"],
  samples: [
    { text: '{"level":"error","event":"x"}', labels: { service: "api" }, level: "error", component: "api", entity: null, request_id: "abc123", attributes: { event: "x" } },
  ],
  model: "used",
  notes: ["Read the last hour of DEV's lines."],
  ...over,
});

function page(at = "/catalog/log-mapping") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[at]}>
        <LogMapping />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const suggest = async () => {
  await screen.findByText(/How ProbeApp's log lines are read/);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /Suggest from Loki/ }));
  });
  return screen.findByRole("region", { name: "Suggested log mapping" });
};

beforeEach(() => {
  fetchLogMapping.mockReset();
  saveLogMapping.mockReset();
  suggestLogMapping.mockReset();
  ask.mockReset();
  toast.mockClear();
  admin = true;
  fetchLogMapping.mockResolvedValue(saved);
  suggestLogMapping.mockResolvedValue(suggestion());
  saveLogMapping.mockResolvedValue({ ...saved, revision: 4 });
});

describe("suggesting a log mapping from Loki", () => {
  it("starts the suggestion on arrival from a Set up log reading link, for that link's environment", async () => {
    page("/catalog/log-mapping?suggest=PROD");
    expect(await screen.findByRole("region", { name: "Suggested log mapping" })).toBeTruthy();
    expect(suggestLogMapping).toHaveBeenCalledTimes(1);
    expect(suggestLogMapping).toHaveBeenCalledWith("PROBEAPP", "PROD", true);
    expect((screen.getByRole("combobox", { name: /Environment/ }) as HTMLSelectElement).value).toBe("PROD");
  });

  it("starts nothing for an environment the application doesn't have", async () => {
    page("/catalog/log-mapping?suggest=NOPE");
    await screen.findByText(/How ProbeApp's log lines are read/);
    expect(suggestLogMapping).not.toHaveBeenCalled();
  });

  it("asks for the scope's environment with the model by default, and shows the suggestion for review", async () => {
    page();
    const review = await suggest();
    expect(suggestLogMapping).toHaveBeenCalledWith("PROBEAPP", "DEV", true);
    const r = within(review);
    expect(r.getByText(/Suggested from 1000 lines of DEV/)).toBeTruthy();
    expect(r.getByText("Formats: json: 950, plain: 50")).toBeTruthy();
    expect(r.getByText("The model filled some gaps (marked)")).toBeTruthy();

    // Per field: filled share, sources, at most 5 examples, the note and the AI tag.
    expect(r.getByText("98%")).toBeTruthy();
    expect(r.getByText("12%")).toBeTruthy();
    expect(r.getByText("JSON key level")).toBeTruthy();
    expect(r.getByText("fatal")).toBeTruthy();
    expect(r.queryByText("trace")).toBeNull();
    expect(r.getByText("Only load lines name a table")).toBeTruthy();
    expect(r.getAllByText("suggested by the AI")).toHaveLength(1);
    expect(r.getByText("none found")).toBeTruthy();

    // Attributes, unknown levels, notes and the parsed samples.
    expect(r.getByText("JSON key event")).toBeTruthy();
    expect(r.getByText("40%")).toBeTruthy();
    expect(r.getByText(/These level spellings weren't recognised/)).toBeTruthy();
    expect(r.getByText("notice2")).toBeTruthy();
    expect(r.getByText("Read the last hour of DEV's lines.")).toBeTruthy();
    expect(r.getByText('{"level":"error","event":"x"}')).toBeTruthy();
    expect(r.getByText("abc123")).toBeTruthy();
    expect(r.getByText("event=x")).toBeTruthy();
  });

  it("asks for the environment chosen, without the model when the box is unticked", async () => {
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    fireEvent.change(screen.getByLabelText("Environment"), { target: { value: "PROD" } });
    fireEvent.click(screen.getByLabelText(/Ask the AI model about what code can't find/));
    suggestLogMapping.mockResolvedValue(suggestion({ model: "off", unknown_levels: [], notes: [] }));
    const review = await suggest();
    expect(suggestLogMapping).toHaveBeenCalledWith("PROBEAPP", "PROD", false);
    expect(within(review).getByText("Not asked: you unticked the AI option")).toBeTruthy();
    expect(within(review).queryByText(/weren't recognised/)).toBeNull();
  });

  it("shows that it is busy while the answer is awaited", async () => {
    let answer: (s: LogMappingSuggestion) => void = () => undefined;
    suggestLogMapping.mockImplementation(() => new Promise((resolve) => (answer = resolve)));
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    fireEvent.click(screen.getByRole("button", { name: /Suggest from Loki/ }));
    const busy = await screen.findByRole("button", { name: /Reading Loki/ });
    expect((busy as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/can take up to a minute/)).toBeTruthy();
    await act(async () => answer(suggestion()));
    expect(await screen.findByRole("region", { name: "Suggested log mapping" })).toBeTruthy();
  });

  it("shows the backend's message as it is when it can't suggest", async () => {
    suggestLogMapping.mockRejectedValue(new ApiError("DEV's saved map has no Loki box.", "NO_LOKI", 422));
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Suggest from Loki/ }));
    });
    expect((await screen.findByRole("alert")).textContent).toContain("DEV's saved map has no Loki box.");
    expect(screen.queryByRole("region", { name: "Suggested log mapping" })).toBeNull();
  });

  it("is offered to Admins only", async () => {
    admin = false;
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    expect(screen.queryByRole("button", { name: /Suggest from Loki/ })).toBeNull();
  });

  it("says each model outcome in plain words", () => {
    expect(modelOutcome("not_asked")).toBe("Code found everything; the model wasn't needed");
    expect(modelOutcome("no_change")).toBe("The model was asked but found nothing better");
    expect(modelOutcome("no_model")).toBe("No AI model is linked to the Assistant agent");
    expect(modelOutcome("model_down")).toBe("The AI model is unavailable right now");
    expect(modelOutcome("invalid_answer")).toBe("The model's answer couldn't be used");
    expect(modelOutcome("paused")).toBe("The Assistant agent is paused for this environment, so the model wasn't asked");
    expect(modelOutcome("quota")).toBe("The model couldn't be asked (quota)");
  });
});

describe("using a suggested draft", () => {
  it("puts the draft in the editor unsaved, and the usual save sends it with a reason", async () => {
    page();
    await suggest();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Use this draft/ }));
    });
    expect(ask).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "Suggested log mapping" })).toBeNull();
    expect(screen.getByText(/The suggested mapping is in the editor, not saved/)).toBeTruthy();
    expect(screen.getByDisplayValue("detected_level")).toBeTruthy();
    expect(screen.getByDisplayValue("^(?P<value>INFO|ERROR)\\b")).toBeTruthy();
    expect(screen.getByDisplayValue("req")).toBeTruthy();
    expect(screen.getByDisplayValue("warning")).toBeTruthy();
    expect(saveLogMapping).not.toHaveBeenCalled();

    ask.mockResolvedValue("Suggested from DEV's lines");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save the mapping/ }));
    });
    expect(saveLogMapping).toHaveBeenCalledWith(
      "PROBEAPP",
      {
        fields: {
          level: { labels: ["detected_level"], json: ["level"], regex: "^(?P<value>INFO|ERROR)\\b" },
          component: {},
          entity: {},
          request_id: { json: ["req"] },
          status: {},
        },
        attributes: { event: { json: ["event"] } },
        levels: { warning: "warn" },
      },
      "Suggested from DEV's lines",
    );
  });

  it("asks before replacing unsaved changes, and keeps them when told no", async () => {
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    fireEvent.change(screen.getByDisplayValue("severity"), { target: { value: "sev" } });
    await suggest();
    ask.mockResolvedValue(null);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Use this draft/ }));
    });
    expect((ask.mock.calls[0]![0] as { title: string }).title).toBe("Replace your unsaved changes?");
    expect(screen.getByDisplayValue("sev")).toBeTruthy();
    expect(screen.queryByDisplayValue("detected_level")).toBeNull();
    expect(screen.getByRole("region", { name: "Suggested log mapping" })).toBeTruthy();

    ask.mockResolvedValue("");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Use this draft/ }));
    });
    await waitFor(() => expect(screen.getByDisplayValue("detected_level")).toBeTruthy());
    expect(screen.queryByDisplayValue("sev")).toBeNull();
  });

  it("discards the draft on Close and leaves the editor as it was", async () => {
    page();
    await suggest();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("region", { name: "Suggested log mapping" })).toBeNull();
    expect(screen.getByDisplayValue("severity")).toBeTruthy();
    expect(screen.queryByDisplayValue("detected_level")).toBeNull();
    expect(ask).not.toHaveBeenCalled();
  });
});

describe("HTTP statuses", () => {
  it("reads 5xx as errors unless told otherwise, and saves the list only when it differs", async () => {
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    const statuses = screen.getByLabelText("HTTP statuses that are errors") as HTMLInputElement;
    expect(statuses.value).toBe("5xx");
    fireEvent.change(statuses, { target: { value: "5XX, 401, 429" } });
    ask.mockResolvedValue("Sign-in failures matter here");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save the mapping/ }));
    });
    const [, body] = saveLogMapping.mock.calls[0] as [string, LogMappingBody];
    expect(body.error_statuses).toEqual(["5xx", "401", "429"]);
    expect(body.fields?.level).toEqual({ labels: ["severity"] });
  });

  it("keeps a mapping that never set it unchanged", async () => {
    page();
    await screen.findByText(/How ProbeApp's log lines are read/);
    fireEvent.change(screen.getByDisplayValue("severity"), { target: { value: "severity, lvl" } });
    ask.mockResolvedValue("Another label");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Save the mapping/ }));
    });
    const [, body] = saveLogMapping.mock.calls[0] as [string, LogMappingBody];
    expect("error_statuses" in body).toBe(false);
  });
});
