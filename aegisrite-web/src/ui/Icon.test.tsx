import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { ICONS } from "./icons";
import { Icon, iconShapes } from "./kit";

// Icons are built as React elements from their markup, never set as HTML (SecureRite REACT-XSS-001).
describe("Icon", () => {
  it("reads every shape of every icon", () => {
    for (const [name, markup] of Object.entries(ICONS)) {
      const tags = markup.match(/<[a-z]+/g) ?? [];
      expect(iconShapes(markup).map((s) => s.tag), name).toEqual(tags.map((t) => t.slice(1)));
    }
  });

  it("renders the shapes with their attributes", () => {
    const { container } = render(
      <MemoryRouter>
        <Icon name="sliders" />
      </MemoryRouter>,
    );
    const lines = container.querySelectorAll("svg > line");
    expect(lines).toHaveLength(9);
    expect(lines[0]?.getAttribute("x1")).toBe("21");
  });

  it("leaves out anything that is not a plain shape", () => {
    const shapes = iconShapes('<script>alert(1)</script><path d="M1 1" onload="x()"/><img src=x onerror="y()"/>');
    expect(shapes).toEqual([{ tag: "path", attrs: { d: "M1 1" } }]);
    expect(iconShapes('<circle cx="1" cy="2" r="3"/>')).toEqual([{ tag: "circle", attrs: { cx: "1", cy: "2", r: "3" } }]);
  });
});
