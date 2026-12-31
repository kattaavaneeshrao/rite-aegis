import { fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { Component, ComponentType } from "../api/maps";
import { Canvas } from "./Canvas";

const comp = (id: string, x: number, y: number): Component => ({ id, type: "backend", name: id.toUpperCase(), x, y, values: {} });
const types = { backend: { key: "backend", shape: "system" } } as unknown as Record<string, ComponentType>;
const boxes = [comp("a", 100, 100), comp("b", 400, 100), comp("c", 700, 100)];

// jsdom has no PointerEvent: a MouseEvent carries the coordinates.
(window as unknown as { PointerEvent: typeof MouseEvent }).PointerEvent = MouseEvent;
// jsdom has no SVG geometry: points are the client coordinates.
(SVGSVGElement.prototype as unknown as { getScreenCTM: () => null }).getScreenCTM = () => null;
(SVGSVGElement.prototype as unknown as { createSVGPoint: () => unknown }).createSVGPoint = () => {
  const pt = { x: 0, y: 0, matrixTransform: () => ({ x: pt.x, y: pt.y }) };
  return pt;
};

function setup(links: { id: string; a: string; b: string; label: string }[], onConnect = vi.fn()) {
  const view = render(<Canvas components={boxes} links={links} types={types} status={{}} edit selected={null} selectedLink={null} onSelect={vi.fn()} onConnect={onConnect} onMove={vi.fn()} />);
  // jsdom has no layout: say which box is under the pointer.
  let over: string | null = null;
  document.elementFromPoint = () => (over ? (view.container.querySelector(`[data-node="${over}"] rect`) as Element) : null);
  return { view, onConnect, hover: (id: string | null) => (over = id) };
}
const handle = (c: HTMLElement, id: string) => c.querySelector(`[data-node="${id}"] .handle`) as Element;
const svgOf = (c: HTMLElement) => c.querySelector("svg") as SVGSVGElement;

afterEach(() => {
  document.elementFromPoint = undefined as never;
});

describe("the map canvas connections", () => {
  it("draws each connection as an arrow from its first box to its second", () => {
    const { view } = setup([{ id: "l1", a: "a", b: "b", label: "calls" }]);
    const line = view.container.querySelector("g > line[marker-end]");
    expect(line?.getAttribute("marker-end")).toMatch(/^url\(#arrow-/);
    expect(view.container.querySelector("title")?.textContent).toBe("A → B: calls");
  });

  it("lights up the box under a dragged connection, and connects on release", () => {
    const { view, onConnect, hover } = setup([]);
    fireEvent.pointerDown(handle(view.container, "a"), { clientX: 10, clientY: 10 });
    hover("b");
    fireEvent.pointerMove(svgOf(view.container), { clientX: 200, clientY: 50 });
    expect(view.container.textContent).toContain("Release to connect");
    fireEvent.pointerUp(svgOf(view.container), { clientX: 200, clientY: 50 });
    expect(onConnect).toHaveBeenCalledWith("a", "b");
    expect(view.container.textContent).not.toContain("Release to connect");
  });

  it("says a box is already connected and does not connect it", () => {
    const { view, onConnect, hover } = setup([{ id: "l1", a: "b", b: "a", label: "x" }]);
    fireEvent.pointerDown(handle(view.container, "a"), { clientX: 10, clientY: 10 });
    hover("b");
    fireEvent.pointerMove(svgOf(view.container), { clientX: 200, clientY: 50 });
    expect(view.container.textContent).toContain("Already connected");
    fireEvent.pointerUp(svgOf(view.container), { clientX: 200, clientY: 50 });
    expect(onConnect).not.toHaveBeenCalled();
  });

  it("connects by clicking the handle and then a box, and Esc cancels", () => {
    const { view, onConnect } = setup([]);
    fireEvent.pointerDown(handle(view.container, "a"), { clientX: 10, clientY: 10 });
    fireEvent.pointerUp(svgOf(view.container), { clientX: 10, clientY: 10 });
    expect(view.container.textContent).toContain("Click a box to connect");
    fireEvent.pointerDown(view.container.querySelector('[data-node="c"]')!);
    expect(onConnect).toHaveBeenCalledWith("a", "c");

    fireEvent.pointerDown(handle(view.container, "b"), { clientX: 10, clientY: 10 });
    fireEvent.pointerUp(svgOf(view.container), { clientX: 10, clientY: 10 });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(view.container.textContent).not.toContain("Click a box to connect");
  });
});
