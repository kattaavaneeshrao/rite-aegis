/* The answer's Markdown, as the agent writes it, shown for reading in a chat panel: paragraphs, headings, bulleted
   and numbered lists, code blocks, and **bold**, *italic* and `code` within a line. Built as React elements from the
   text, never as HTML, so nothing in an answer can run or inject markup. A half-written answer (still streaming)
   renders what is complete so far.

   Models write for chat more loosely than Markdown means, so it reads them as a person would:
   - a line break starts a new line (Markdown would run the lines together);
   - a line that is all bold ("**F01 – 502 Bad Gateway**") is a heading;
   - an indented line not under a list is a list item. */

import type { ReactNode } from "react";

const INLINE = /(\*\*[^*\n]+\*\*|`[^`\n]+`|\*[^*\s][^*\n]*\*|_[^_\s][^_\n]*_)/g;

function inline(text: string): ReactNode[] {
  return text.split(INLINE).map((part, i) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) return <strong key={i}>{part.slice(2, -2)}</strong>;
    if (part.startsWith("`") && part.endsWith("`") && part.length > 2) return <code key={i}>{part.slice(1, -1)}</code>;
    if ((part.startsWith("*") && part.endsWith("*")) || (part.startsWith("_") && part.endsWith("_")))
      return part.length > 2 ? <em key={i}>{part.slice(1, -1)}</em> : part;
    return part;
  });
}

type Block =
  | { kind: "p"; lines: string[] }
  | { kind: "h"; text: string }
  // plain: made of indented lines, without bullets, where each line is an item.
  | { kind: "ul" | "ol"; items: string[]; plain?: boolean }
  | { kind: "code"; lines: string[] };

const BULLET = /^\s*[-*+•]\s+(.*)$/;
const NUMBERED = /^\s*\d+[.)]\s+(.*)$/;
const HEADING = /^#{1,6}\s+(.*)$/;
// A line that is bold and nothing else, maybe ending in a colon.
const BOLD_LINE = /^\s*\*\*([^*]+)\*\*\s*:?\s*$/;
const INDENTED = /^(\s{2,}|\t)\S/;

/** The text's blocks, line by line. */
export function blocks(text: string): Block[] {
  const found: Block[] = [];
  let fenced: Block | null = null;
  let broken = true; // the next line starts a new block
  for (const line of text.replace(/\r/g, "").split("\n")) {
    if (line.trim().startsWith("```")) {
      if (fenced) fenced = null;
      else {
        fenced = { kind: "code", lines: [] };
        found.push(fenced);
      }
      broken = true;
      continue;
    }
    if (fenced && fenced.kind === "code") {
      fenced.lines.push(line);
      continue;
    }
    const prev = found[found.length - 1];
    if (!line.trim()) {
      broken = true;
      continue;
    }
    const heading = HEADING.exec(line) ?? BOLD_LINE.exec(line);
    const bullet = BULLET.exec(line);
    const numbered = NUMBERED.exec(line);
    if (heading) {
      found.push({ kind: "h", text: heading[1]!.trim() });
      broken = true;
    } else if (bullet || numbered) {
      const kind = bullet ? "ul" : "ol";
      const item = (bullet ?? numbered)![1]!;
      // Items with blank lines between them are still one list.
      if (prev && prev.kind === kind) prev.items.push(item);
      else found.push({ kind, items: [item] });
      broken = false;
    } else if (INDENTED.test(line) && prev && (prev.kind === "ul" || prev.kind === "ol") && !prev.plain && !broken) {
      // A continued list item.
      prev.items[prev.items.length - 1] += ` ${line.trim()}`;
    } else if (INDENTED.test(line)) {
      // Indented steps under a line, written without bullets.
      if (prev && prev.kind === "ul" && prev.plain && !broken) prev.items.push(line.trim());
      else found.push({ kind: "ul", items: [line.trim()], plain: true });
      broken = false;
    } else if (prev && prev.kind === "p" && !broken) {
      prev.lines.push(line.trim());
    } else {
      found.push({ kind: "p", lines: [line.trim()] });
      broken = false;
    }
  }
  return found;
}

export function Markdown({ text }: { text: string }) {
  return (
    <div className="md">
      {blocks(text).map((b, i) => {
        if (b.kind === "h") return <h4 key={i}>{inline(b.text)}</h4>;
        if (b.kind === "ul" || b.kind === "ol") {
          const List = b.kind;
          return (
            <List key={i}>
              {b.items.map((item, j) => (
                <li key={j}>{inline(item)}</li>
              ))}
            </List>
          );
        }
        if (b.kind === "code")
          return (
            <pre key={i}>
              <code>{b.lines.join("\n")}</code>
            </pre>
          );
        // Each line its own, as it was written.
        if (b.kind !== "p") return null;
        return (
          <div key={i} className="md__p">
            {b.lines.map((line, j) => (
              <p key={j}>{inline(line)}</p>
            ))}
          </div>
        );
      })}
    </div>
  );
}
