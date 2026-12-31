/* A small, dependency-free accessibility audit (jest-axe is not installable offline). It checks what the console's own markup can get
   wrong: names on controls, table headers, status shown by icon as well as colour, unique ids, no positive tabindex. */

const nameOf = (el: Element): string => {
  const aria = el.getAttribute("aria-label")?.trim();
  if (aria) return aria;
  const by = el.getAttribute("aria-labelledby");
  if (by) {
    const t = by.split(/\s+/).map((id) => el.ownerDocument.getElementById(id)?.textContent ?? "").join(" ").trim();
    if (t) return t;
  }
  const labels = (el as HTMLInputElement).labels;
  if (labels && labels.length) {
    const t = Array.from(labels).map((l) => l.textContent ?? "").join(" ").trim();
    if (t) return t;
  }
  if (el.tagName === "INPUT" && ["submit", "button", "reset"].includes((el as HTMLInputElement).type)) return (el as HTMLInputElement).value;
  return (el.textContent ?? "").trim() || el.getAttribute("title")?.trim() || (el.querySelector("img[alt]")?.getAttribute("alt") ?? "");
};

/** Problems found in `root`; an empty list is a pass. */
export function a11yProblems(root: Element): string[] {
  const out: string[] = [];
  const at = (el: Element) => `<${el.tagName.toLowerCase()}${el.className && typeof el.className === "string" ? ` class="${el.className}"` : ""}>`;
  root.querySelectorAll("input:not([type=hidden]), select, textarea").forEach((el) => {
    if (!nameOf(el)) out.push(`form control without a label: ${at(el)}`);
  });
  root.querySelectorAll("button, a[href], [role=button], [role=tab], [role=link]").forEach((el) => {
    if (!nameOf(el)) out.push(`button or link without a name: ${at(el)}`);
  });
  root.querySelectorAll("img").forEach((el) => {
    if (!el.hasAttribute("alt")) out.push("image without alt");
  });
  root.querySelectorAll("svg").forEach((el) => {
    if (el.getAttribute("aria-hidden") !== "true" && !el.querySelector("title") && !el.getAttribute("aria-label") && !el.closest("[aria-hidden=true]") && el.getAttribute("role") !== "img")
      out.push(`svg that is neither hidden nor named: ${at(el)}`);
  });
  root.querySelectorAll("th").forEach((el) => {
    if (!el.getAttribute("scope") && !el.closest("[role=presentation]")) out.push(`th without scope: "${(el.textContent ?? "").trim().slice(0, 30)}"`);
  });
  root.querySelectorAll("table").forEach((t) => {
    if (!t.querySelector("th") && t.getAttribute("role") !== "presentation") out.push("table without header cells");
  });
  root.querySelectorAll("[tabindex]").forEach((el) => {
    if (Number(el.getAttribute("tabindex")) > 0) out.push(`positive tabindex: ${at(el)}`);
  });
  const seen = new Set<string>();
  root.querySelectorAll("[id]").forEach((el) => {
    if (seen.has(el.id)) out.push(`duplicate id "${el.id}"`);
    seen.add(el.id);
  });
  // status never by colour alone: a toned chip has an icon (or says it in words only if it is neutral/brand)
  root.querySelectorAll(".chip--ok, .chip--warn, .chip--bad, .chip--critical, .chip--info").forEach((el) => {
    if (!el.querySelector("svg")) out.push(`toned chip without an icon: "${(el.textContent ?? "").trim()}"`);
  });
  return out;
}

export const expectAccessible = (root: Element) => {
  const p = a11yProblems(root);
  if (p.length) throw new Error(`Accessibility problems:\n - ${p.join("\n - ")}`);
};
