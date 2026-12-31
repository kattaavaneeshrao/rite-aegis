import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { OverlayProvider, useOverlays, type AskResult } from "./overlays";

function Opener({ onResult, reasonOrExtra }: { onResult: (r: AskResult | null) => void; reasonOrExtra?: boolean }) {
  const { askDetailed } = useOverlays();
  return (
    <button
      onClick={() =>
        void askDetailed({
          title: "Reject A01?",
          reason: "Reason",
          reasonOrExtra,
          extra: { label: "Instruction for the Decision agent", hint: "Optional. Planning will make a new plan that follows this.", min: 3, max: 1000 },
          ok: "Reject",
        }).then(onResult)
      }
    >
      open
    </button>
  );
}

describe("a dialog with an extra box", () => {
  const open = async (onResult: (r: AskResult | null) => void, reasonOrExtra = false) => {
    render(
      <OverlayProvider>
        <Opener onResult={onResult} reasonOrExtra={reasonOrExtra} />
      </OverlayProvider>,
    );
    await act(async () => {
      fireEvent.click(screen.getByText("open"));
    });
  };

  it("shows the label and the hint, and answers with both texts", async () => {
    let result: AskResult | null = null;
    await open((r) => (result = r));
    expect(screen.getByText("Optional. Planning will make a new plan that follows this.")).toBeTruthy();
    const [reason, instruction] = screen.getAllByRole("textbox");
    fireEvent.change(reason!, { target: { value: "Wrong table" } });
    fireEvent.change(instruction!, { target: { value: "  Use A03  " } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    });
    expect(result).toEqual({ reason: "Wrong table", extra: "Use A03" });
  });

  it("does not need the extra box filled, but still needs the reason", async () => {
    let result: AskResult | null = null;
    await open((r) => (result = r));
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    expect(screen.getByText("Please give a reason (3 characters or more).")).toBeTruthy();
    fireEvent.change(screen.getAllByRole("textbox")[0]!, { target: { value: "Not now" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    });
    expect(result).toEqual({ reason: "Not now", extra: "" });
  });
});

describe("a reject dialog that takes a reason, an instruction, or both", () => {
  const open = async (onResult: (r: AskResult | null) => void) => {
    render(
      <OverlayProvider>
        <Opener onResult={onResult} reasonOrExtra />
      </OverlayProvider>,
    );
    await act(async () => {
      fireEvent.click(screen.getByText("open"));
    });
  };
  const type = (box: number, value: string) => fireEvent.change(screen.getAllByRole("textbox")[box]!, { target: { value } });
  const reject = () => fireEvent.click(screen.getByRole("button", { name: "Reject" }));

  it("lets a person reject with only an instruction", async () => {
    let result: AskResult | null = null;
    await open((r) => (result = r));
    type(1, "Use A03 on orders instead");
    await act(async () => {
      reject();
    });
    expect(result).toEqual({ reason: "", extra: "Use A03 on orders instead" });
  });

  it("still lets a person reject with only a reason", async () => {
    let result: AskResult | null = null;
    await open((r) => (result = r));
    type(0, "Not now");
    await act(async () => {
      reject();
    });
    expect(result).toEqual({ reason: "Not now", extra: "" });
  });

  it("needs one of the two", async () => {
    let result: AskResult | null | undefined;
    await open((r) => (result = r));
    reject();
    expect(screen.getByText('Give a reason, or fill in "Instruction for the Decision agent".')).toBeTruthy();
    expect(result).toBeUndefined();
  });

  it("refuses an instruction under 3 characters, even with a reason", async () => {
    let result: AskResult | null | undefined;
    await open((r) => (result = r));
    type(0, "Not now");
    type(1, "ab");
    reject();
    expect(screen.getByText("Instruction for the Decision agent needs 3 to 1000 characters.")).toBeTruthy();
    expect(result).toBeUndefined();
  });

  it("refuses an instruction over 1000 characters, and takes exactly 1000", async () => {
    let result: AskResult | null | undefined;
    await open((r) => (result = r));
    type(1, "x".repeat(1001));
    reject();
    expect(screen.getByText("Instruction for the Decision agent needs 3 to 1000 characters.")).toBeTruthy();
    expect(result).toBeUndefined();
    type(1, "x".repeat(1000));
    await act(async () => {
      reject();
    });
    expect(result).toEqual({ reason: "", extra: "x".repeat(1000) });
  });

  it("does not let a too-short instruction stand in for the reason", async () => {
    let result: AskResult | null | undefined;
    await open((r) => (result = r));
    type(1, "ab");
    reject();
    expect(screen.getByText("Instruction for the Decision agent needs 3 to 1000 characters.")).toBeTruthy();
    expect(screen.getByText('Give a reason, or fill in "Instruction for the Decision agent".')).toBeTruthy();
    expect(result).toBeUndefined();
  });

  it("refuses a reason of 1 or 2 characters, which the service refuses", async () => {
    let result: AskResult | null | undefined;
    await open((r) => (result = r));
    type(0, "no");
    type(1, "Use A03");
    reject();
    expect(screen.getByText("A reason needs 3 characters or more.")).toBeTruthy();
    expect(result).toBeUndefined();
  });
});

describe("a dialog that asks for the key to be typed back", () => {
  function DeleteOpener({ onResult }: { onResult: (r: string | null) => void }) {
    const { ask } = useOverlays();
    return (
      <button onClick={() => void ask({ title: "Delete SHOPTOTALS?", typeToConfirm: "SHOPTOTALS", reason: "Why", tone: "critical", ok: "Delete application" }).then(onResult)}>
        open
      </button>
    );
  }

  const open = async (onResult: (r: string | null) => void) => {
    render(
      <OverlayProvider>
        <DeleteOpener onResult={onResult} />
      </OverlayProvider>,
    );
    await act(async () => {
      fireEvent.click(screen.getByText("open"));
    });
  };

  it("keeps the button disabled until the key matches, case aside", async () => {
    let result: string | null | undefined;
    await open((r) => (result = r));
    const button = screen.getByRole("button", { name: "Delete application" }) as HTMLButtonElement;
    const [reason, typed] = screen.getAllByRole("textbox");
    fireEvent.change(reason!, { target: { value: "registered by mistake" } });
    fireEvent.change(typed!, { target: { value: "SHOPTOTAL" } });
    expect(button.disabled).toBe(true);
    await act(async () => {
      fireEvent.click(button);
    });
    expect(result).toBeUndefined();

    fireEvent.change(typed!, { target: { value: " shoptotals " } });
    expect(button.disabled).toBe(false);
    await act(async () => {
      fireEvent.click(button);
    });
    expect(result).toBe("registered by mistake");
  });

  it("says what to type", async () => {
    await open(() => undefined);
    expect(screen.getByText("SHOPTOTALS").closest("label")?.textContent).toContain("Type SHOPTOTALS to confirm");
  });
});
