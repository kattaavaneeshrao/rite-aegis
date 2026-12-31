import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import type { Agent, AgentControl } from "../api/types";

const api = vi.fn();
const post = vi.fn();
const put = vi.fn();
vi.mock("../api/client", async (original) => ({
  ...(await original<typeof import("../api/client")>()),
  api: (...args: unknown[]) => api(...args),
  post: (...args: unknown[]) => post(...args),
  put: (...args: unknown[]) => put(...args),
}));
vi.mock("../session", () => ({
  useSession: () => ({
    user: { email: "bob@example.com" },
    can: { manage: true, approve: true, stop: true, admin: true },
    withFreshSignIn: <T,>(action: () => Promise<T>) => action(),
  }),
}));
const toast = vi.fn();
vi.mock("../ui/overlays", () => ({
  useOverlays: () => ({ ask: () => Promise.resolve("because"), toast }),
}));

import { Agents } from "./Agents";

const agent = (key: string, name: string, over: Partial<Agent> = {}): Agent => ({
  key,
  name,
  identity: `agent-${key}`,
  kind: "worker",
  autonomy_max: "A1",
  status: "running",
  last_heartbeat_at: null,
  decisions_24h: 0,
  description: `${name} does its part.`,
  triggered_by: "",
  tools: [],
  guardrails: [],
  uses_model: false,
  ai_model_id: null,
  ai_model: null,
  ...over,
});

const AGENTS: Agent[] = [
  agent("detect", "Detect agent", { modes: [{ product: "ritesync", environment: "dev", mode: "shadow" }] as Agent["modes"] }),
  agent("diagnose", "Diagnose agent"),
  agent("planning", "Decision agent"),
  agent("verify", "Verify agent"),
  agent("oversight", "Oversight agent"),
  agent("audit", "Audit agent"),
  agent("assistant", "Assistant agent"),
];
// As the backend lists them (by kind, then key), not in the order they run.
const SDLC: Agent[] = [
  agent("sdlc_coder", "SDLC Coder", { uses_model: true, ai_model_id: "m-fit" }),
  agent("sdlc_planner", "SDLC Planner", { uses_model: true, ai_model_id: "m-fit" }),
  agent("sdlc_post_qa", "SDLC Post QA", { uses_model: true }),
  agent("sdlc_pre_qa", "SDLC Pre QA", { uses_model: true }),
  agent("sdlc_reviewer", "SDLC Reviewer", { uses_model: true }),
];
// The planned external agent the SDLC agents replaced; the registry still has its row.
const RETIRED: Agent = agent("coding", "Coding agent");
const model = (id: string, name: string, over: Record<string, unknown> = {}) => ({
  id,
  name,
  kind: "OpenAI-compatible",
  family: "open_source",
  base_url: "http://qwen:8000/v1",
  model: "qwen3",
  api_key: { set: false, hint: "" },
  timeout_seconds: 20,
  answer_timeout_seconds: 40,
  max_input_chars: 24000,
  outside_network: false,
  fit_for_coding: false,
  structured_output: "json_schema",
  last_test: {},
  used_by: [],
  updated_by: "",
  updated_at: "",
  ...over,
});
const MODELS = [model("m-fit", "Code Qwen", { fit_for_coding: true, used_by: ["SDLC Planner", "SDLC Coder"] }), model("m-chat", "Chat Qwen")];
const KINDS = [{ label: "OpenAI-compatible", family: "open_source", url_placeholder: "http://x/v1", model_placeholder: "m", structured_output: "json_schema", hint: "Any server." }];
let agents: Agent[] = AGENTS;
let models: unknown[] = [];
const CONTROL: AgentControl = { product: null, environment: null, paused: false, forced_shadow: false, allow_list: [], updated_by: "", updated_at: "" };

const answer = (controls: AgentControl[]) => (endpoint: string) => {
  if (endpoint === "/api/v1/agents") return Promise.resolve(agents);
  if (endpoint === "/api/v1/agents/planning/controls") return Promise.resolve(controls);
  if (endpoint === "/api/v1/ai-models") return Promise.resolve(models);
  if (endpoint === "/api/v1/ai-models/kinds") return Promise.resolve(KINDS);
  return Promise.reject(new Error(`unexpected ${endpoint}`));
};

const renderPage = (at = "/agents") => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[at]}>
        <Routes>
          <Route path="/agents/:tab?" element={<Agents />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

beforeEach(() => {
  agents = AGENTS;
  models = [];
  api.mockReset().mockImplementation(answer([CONTROL]));
  post.mockReset().mockResolvedValue({});
  put.mockReset().mockResolvedValue({});
  toast.mockReset();
});

describe("the Agents page", () => {
  it("lists the seven agents under their new names", async () => {
    renderPage();
    for (const name of ["Detect agent", "Diagnose agent", "Decision agent", "Verify agent", "Oversight agent", "Audit agent", "Assistant agent"])
      expect(await screen.findByRole("heading", { name })).toBeTruthy();
  });

  it("reads the Decision agent's controls, and no legacy path", async () => {
    renderPage();
    await screen.findByText("Decision agent: pause and resume");
    const paths = api.mock.calls.map((c) => String(c[0]));
    expect(paths).toContain("/api/v1/agents/planning/controls");
    expect(paths.filter((p) => /remediation|solution|detection|\/agents\/ai\//.test(p))).toEqual([]);
  });

  it("pauses the Decision agent through its new path", async () => {
    renderPage();
    await screen.findByText("Decision agent: pause and resume");
    fireEvent.click(await screen.findByRole("button", { name: "Pause" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/api/v1/agents/planning:pause", { reason: "because" }));
  });

  it("resumes the Decision agent through its new path", async () => {
    api.mockImplementation(answer([{ ...CONTROL, paused: true }]));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Resume" }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/api/v1/agents/planning:resume", { reason: "because" }));
  });

  it("changes the Detect agent's mode through its new path", async () => {
    renderPage();
    const select = await screen.findByRole("combobox");
    fireEvent.change(select, { target: { value: "live" } });
    await waitFor(() => expect(put).toHaveBeenCalledWith("/api/v1/agents/detect/modes/ritesync/dev", { mode: "live", reason: "because" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Detect agent in dev is now Live.", "ok"));
  });
});

describe("the SDLC agents on the Agents page", () => {
  beforeEach(() => {
    agents = [RETIRED, ...AGENTS, ...SDLC];
    models = MODELS;
  });

  it("groups the five SDLC agents under their own heading, after the other agents, in the order they run", async () => {
    renderPage();
    const group = await screen.findByRole("heading", { name: "SDLC agents" });
    const order = ["SDLC Pre QA", "SDLC Planner", "SDLC Coder", "SDLC Reviewer", "SDLC Post QA"];
    const cards = await Promise.all(order.map((name) => screen.findByRole("heading", { name })));
    // each follows the group's heading and the one before it; the existing agents come before the group
    for (const [n, card] of cards.entries()) {
      expect(group.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      if (n) expect(cards[n - 1]!.compareDocumentPosition(card) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
      expect(within(card.closest("section")!).getByText(`Step ${n + 1} of 5`)).toBeTruthy();
    }
    const assistant = screen.getByRole("heading", { name: "Assistant agent" });
    expect(assistant.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(screen.getByText(/Only models marked fit for coding can be linked to SDLC Pre QA, SDLC Planner, SDLC Coder and SDLC Post QA/)).toBeTruthy();
  });

  it("shows each agent once, and not the retired Coding agent", async () => {
    renderPage();
    await screen.findByRole("heading", { name: "SDLC agents" });
    expect(screen.queryByRole("heading", { name: "Coding agent" })).toBeNull();
    for (const a of [...AGENTS, ...SDLC]) expect(screen.getAllByRole("heading", { name: a.name })).toHaveLength(1);
  });

  it("has no SDLC group when the service lists none of those agents", async () => {
    agents = AGENTS;
    renderPage();
    await screen.findByRole("heading", { name: "Detect agent" });
    expect(screen.queryByRole("heading", { name: "SDLC agents" })).toBeNull();
  });

  it("marks the models that are not fit for coding in the lists of Pre QA, the Planner, the Coder and Post QA, not the Reviewer's", async () => {
    renderPage();
    const options = async (name: string) => {
      const card = (await screen.findByRole("heading", { name })).closest("section")!;
      return [...card.querySelectorAll("option")].map((o) => o.textContent);
    };
    await waitFor(async () => expect(await options("SDLC Planner")).toContain("Code Qwen · OpenAI-compatible"));
    expect(await options("SDLC Planner")).toContain("Chat Qwen · OpenAI-compatible · not fit for coding");
    expect(await options("SDLC Pre QA")).toContain("Chat Qwen · OpenAI-compatible · not fit for coding");
    expect(await options("SDLC Post QA")).toContain("Chat Qwen · OpenAI-compatible · not fit for coding");
    expect(await options("SDLC Coder")).toContain("Chat Qwen · OpenAI-compatible · not fit for coding");
    expect(await options("SDLC Reviewer")).toContain("Chat Qwen · OpenAI-compatible");
  });

  const choose = async (agentName: string, value: string) => {
    const card = (await screen.findByRole("heading", { name: agentName })).closest("section")!;
    await waitFor(() => expect((card.querySelector("select") as HTMLSelectElement).disabled).toBe(false));
    fireEvent.change(card.querySelector("select")!, { target: { value } });
  };

  it("links a model through :set-model", async () => {
    renderPage();
    await choose("SDLC Reviewer", "m-chat");
    await waitFor(() => expect(post).toHaveBeenCalledWith("/api/v1/agents/sdlc_reviewer:set-model", { model_id: "m-chat", reason: "because" }));
    await waitFor(() => expect(toast).toHaveBeenCalledWith("SDLC Reviewer now uses Chat Qwen.", "ok"));
  });

  it("says plainly that a model not fit for coding cannot be linked", async () => {
    post.mockRejectedValue(new ApiError("Model is not fit for coding", "MODEL_NOT_FIT_FOR_CODING", 422));
    renderPage();
    await choose("SDLC Coder", "m-chat");
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith(
      "Chat Qwen isn't marked fit for coding, so it can't be the model of SDLC Coder. Mark it fit on the AI Models tab (an Admin does that), or choose another model.",
      "bad",
    );
  });

  it("says plainly that the Reviewer must use a different model from the Coder", async () => {
    post.mockRejectedValue(new ApiError("Reviewer model equals coder model", "REVIEWER_SAME_AS_CODER", 422));
    renderPage();
    await choose("SDLC Reviewer", "m-fit");
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(toast).toHaveBeenCalledWith(
      "SDLC Reviewer must use a different model from SDLC Coder, so that a second model checks the Coder's work. Choose another model for it.",
      "bad",
    );
  });

  it("shows any other failure as the service worded it", async () => {
    post.mockRejectedValue(new ApiError("Not allowed", "FORBIDDEN", 403));
    renderPage();
    await choose("SDLC Reviewer", "m-chat");
    await waitFor(() => expect(toast).toHaveBeenCalledWith("Not allowed", "bad"));
  });
});

describe("the fit-for-coding mark on the AI Models tab", () => {
  beforeEach(() => {
    models = MODELS;
  });

  it("shows each model's mark", async () => {
    renderPage("/agents/ai-models");
    expect(await screen.findByText("Code Qwen")).toBeTruthy();
    expect(screen.getAllByText("Fit for coding").some((el) => el.classList.contains("chip"))).toBe(true);
    expect(screen.getAllByText("Not fit for coding")).toHaveLength(1);
  });

  const edit = async (name: string) => {
    const row = (await screen.findByText(name)).closest(".inset")! as HTMLElement;
    await waitFor(() => expect((within(row).getByRole("button", { name: "Edit" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(within(row).getByRole("button", { name: "Edit" }));
  };
  const box = () => screen.getByRole("checkbox", { name: /Fit for coding/ }) as HTMLInputElement;

  it("lets an Admin mark a model fit through the edit form, sending the mark with the settings", async () => {
    put.mockResolvedValue({ model: model("m-chat", "Chat Qwen", { fit_for_coding: true }), test: { ok: true, detail: "answered", latency_ms: 5 } });
    renderPage("/agents/ai-models");
    await edit("Chat Qwen");
    await waitFor(() => expect(screen.getByText("Change Chat Qwen")).toBeTruthy());
    expect(box().checked).toBe(false);
    fireEvent.click(box());
    fireEvent.click(screen.getByRole("button", { name: /Test and save/ }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put.mock.calls[0]![0]).toBe("/api/v1/ai-models/m-chat");
    expect(put.mock.calls[0]![1]).toMatchObject({ fit_for_coding: true, name: "Chat Qwen", reason: "because" });
  });

  it("shows a model that is already fit as checked, and can take the mark off", async () => {
    put.mockResolvedValue({ model: model("m-fit", "Code Qwen"), test: { ok: true, detail: "answered", latency_ms: 5 } });
    renderPage("/agents/ai-models");
    await edit("Code Qwen");
    await waitFor(() => expect(box().checked).toBe(true));
    fireEvent.click(box());
    fireEvent.click(screen.getByRole("button", { name: /Test and save/ }));
    await waitFor(() => expect(put).toHaveBeenCalledTimes(1));
    expect(put.mock.calls[0]![1]).toMatchObject({ fit_for_coding: false });
  });

  it("adds a new model as not fit for coding unless the box is ticked", async () => {
    post.mockResolvedValue({ model: model("m-new", "New"), test: { ok: true, detail: "answered", latency_ms: 5 } });
    renderPage("/agents/ai-models");
    await screen.findByText("Add a model");
    expect(box().checked).toBe(false);
    fireEvent.change(screen.getByPlaceholderText("e.g. Local Qwen"), { target: { value: "New" } });
    fireEvent.click(box());
    fireEvent.click(screen.getByRole("button", { name: /Test and save/ }));
    await waitFor(() => expect(post).toHaveBeenCalledWith("/api/v1/ai-models", expect.objectContaining({ name: "New", fit_for_coding: true })));
  });

  it("says plainly why the mark cannot come off a model an SDLC agent still uses", async () => {
    put.mockRejectedValue(new ApiError("In use by a coding agent", "MODEL_NOT_FIT_FOR_CODING", 422));
    renderPage("/agents/ai-models");
    await edit("Code Qwen");
    await waitFor(() => expect(box().checked).toBe(true));
    fireEvent.click(box());
    fireEvent.click(screen.getByRole("button", { name: /Test and save/ }));
    await waitFor(() => expect(toast).toHaveBeenCalledTimes(1));
    expect(String(toast.mock.calls[0]![0])).toContain("isn't marked fit for coding, so it can't be the model of an SDLC agent");
    expect(toast.mock.calls[0]![1]).toBe("bad");
  });
});

const WARNING = "The Code reviewer uses the same model as the Coding agent, so its review is not independent";

describe("the reviewer independence warning", () => {
  it("shows the service's warning on the agent card and the models tab, and tells the Admin when saving a link raised it", async () => {
    agents = [...AGENTS, ...SDLC].map((a) => (a.key === "sdlc_reviewer" || a.key === "sdlc_coder" ? { ...a, ai_model_id: "m-fit", warnings: [WARNING] } : a));
    models = [model("m-fit", "Code Qwen", { fit_for_coding: true, used_by: ["SDLC Coder", "SDLC Reviewer"], warnings: [WARNING] })];
    post.mockResolvedValue({ ...SDLC[3], warnings: [WARNING] });
    renderPage();
    const card = (await screen.findByRole("heading", { name: "SDLC Reviewer" })).closest("section")!;
    expect(within(card).getByText(WARNING)).toBeTruthy();
    await waitFor(() => expect((card.querySelector("select") as HTMLSelectElement).disabled).toBe(false));
    fireEvent.change(card.querySelector("select")!, { target: { value: "m-fit" } });
    await waitFor(() => expect(toast).toHaveBeenCalledWith(WARNING, "warn"));
  });

  it("shows no warning when the models differ", async () => {
    models = MODELS;
    renderPage("/agents/ai-models");
    await screen.findByText("Code Qwen");
    expect(screen.queryByText(WARNING)).toBeNull();
  });

  it("shows the warning above the models on the AI Models tab", async () => {
    models = [model("m-fit", "Code Qwen", { fit_for_coding: true, used_by: ["SDLC Coder", "SDLC Reviewer"], warnings: [WARNING] })];
    renderPage("/agents/ai-models");
    await screen.findByText("Code Qwen");
    expect(screen.getAllByText(WARNING).length).toBeGreaterThan(0);
  });
});
