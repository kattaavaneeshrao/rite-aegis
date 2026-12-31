import { describe, expect, it } from "vitest";
import { blocks } from "./Markdown";

describe("the answer's Markdown", () => {
  it("reads paragraphs, lists, headings and code blocks", () => {
    const text = [
      "The current RISY rules are:",
      "",
      "- **F01** – 502 Bad Gateway → fix A01",
      "- **F03** – Invalid BIPSessionToken → fix A01",
      "",
      "### Next",
      "1. Allow the actions",
      "2. Switch to Supervised",
      "```",
      "make up",
      "```",
    ].join("\n");
    expect(blocks(text).map((b) => b.kind)).toEqual(["p", "ul", "h", "ol", "code"]);
    const list = blocks(text)[1];
    expect(list?.kind === "ul" && list.items).toEqual(["**F01** – 502 Bad Gateway → fix A01", "**F03** – Invalid BIPSessionToken → fix A01"]);
  });

  it("reads a chat answer as a person would: bold lines as headings, lines as lines, indented steps as a list", () => {
    // As the model wrote it (Ask Aegis, 21 Oct).
    const text = [
      "Here are brief explanations of the RISY fault rules that are currently active:",
      "**F01 – 502 Bad Gateway on a table**",
      "*What it means*: A table load failed because the downstream service returned a 502 error.",
      "*Automatic handling*: auto, MEDIUM. A01 (Re-queue table) will be triggered.",
      "**F04 – Leftover data model \".xdm already exists\"**",
      "*Automatic handling*: auto, MEDIUM. Two actions run in sequence:",
      "  A02 – Remove leftover BIP object, then",
      "  A03 – Re-queue the table.",
    ].join("\n");
    const found = blocks(text);
    expect(found.map((b) => b.kind)).toEqual(["p", "h", "p", "h", "p", "ul"]);
    expect(found[1]).toEqual({ kind: "h", text: "F01 – 502 Bad Gateway on a table" });
    expect(found[2]?.kind === "p" && found[2].lines.length).toBe(2);
    expect(found[5]).toEqual({ kind: "ul", items: ["A02 – Remove leftover BIP object, then", "A03 – Re-queue the table."], plain: true });
    // Under a bulleted list, an indented line continues its item.
    expect(blocks("- one\n  more").at(0)).toEqual({ kind: "ul", items: ["one more"] });
  });

  it("keeps one list across blank lines, and shows a half-written answer as far as it goes", () => {
    expect(blocks("- one\n\n- two").map((b) => b.kind)).toEqual(["ul"]);
    expect(blocks("- **F0").map((b) => b.kind)).toEqual(["ul"]);
    expect(blocks("```\nmake").map((b) => b.kind)).toEqual(["code"]);
  });
});
