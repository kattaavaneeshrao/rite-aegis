import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const pending = vi.fn();
vi.mock("../api/queries", () => ({ usePendingApprovals: () => pending() }));

import { BASE_TITLE, PendingTitle, titleFor } from "./PendingTitle";

const mount = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <PendingTitle />
    </QueryClientProvider>,
  );

describe("the tab title", () => {
  beforeEach(() => {
    pending.mockReset();
    document.title = BASE_TITLE;
  });

  it("says how many approvals are waiting", () => {
    expect(titleFor(0)).toBe("Aegis");
    expect(titleFor(1)).toBe("(1) Pending approval | Aegis");
    expect(titleFor(3)).toBe("(3) Pending approvals | Aegis");
  });

  it("follows the count and goes back to the plain title", () => {
    pending.mockReturnValue({ data: [{}, {}] });
    const view = mount();
    expect(document.title).toBe("(2) Pending approvals | Aegis");
    pending.mockReturnValue({ data: [] });
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <PendingTitle />
      </QueryClientProvider>,
    );
    expect(document.title).toBe("Aegis");
  });

  it("is the plain title before the list loads and after sign-out", () => {
    pending.mockReturnValue({ data: undefined });
    const view = mount();
    expect(document.title).toBe("Aegis");
    pending.mockReturnValue({ data: [{}] });
    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <PendingTitle />
      </QueryClientProvider>,
    );
    expect(document.title).toBe("(1) Pending approval | Aegis");
    view.unmount();
    expect(document.title).toBe("Aegis");
  });
});
