/* A readable unified-diff viewer for the Code section: a summary, and each changed file as a collapsible block of lines
   with old and new line numbers. Text only: nothing in a diff is ever put into the page as markup. */

import { useState } from "react";
import type { CodeDiff, CodeDiffFile } from "../api/types";
import { Chip } from "../ui/kit";

/** More lines than this in one file are cut off in the page (the rest stays in the merge request). */
export const MAX_LINES_SHOWN = 1500;

export type DiffLineKind = "hunk" | "add" | "del" | "ctx" | "note";
export interface DiffLine {
  kind: DiffLineKind;
  /** The line without its leading + - or space. */
  text: string;
  oldNo: number | null;
  newNo: number | null;
}

const HUNK = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/;

/** The lines of one file's patch, numbered. File headers (diff, index, ---, +++) are skipped: the block's title has the path. */
export function diffLines(patch: string): DiffLine[] {
  const out: DiffLine[] = [];
  let oldNo = 0;
  let newNo = 0;
  let inHunk = false;
  for (const raw of patch.replace(/\r\n/g, "\n").split("\n")) {
    const hunk = HUNK.exec(raw);
    if (hunk) {
      oldNo = Number(hunk[1]);
      newNo = Number(hunk[2]);
      inHunk = true;
      out.push({ kind: "hunk", text: raw, oldNo: null, newNo: null });
      continue;
    }
    if (!inHunk) continue; // headers before the first hunk
    if (raw.startsWith("\\")) out.push({ kind: "note", text: raw.replace(/^\\ ?/, ""), oldNo: null, newNo: null });
    else if (raw.startsWith("+")) out.push({ kind: "add", text: raw.slice(1), oldNo: null, newNo: newNo++ });
    else if (raw.startsWith("-")) out.push({ kind: "del", text: raw.slice(1), oldNo: oldNo++, newNo: null });
    else if (raw.startsWith(" ")) out.push({ kind: "ctx", text: raw.slice(1), oldNo: oldNo++, newNo: newNo++ });
    // anything else (a blank line at the end of the text, another file's header) ends nothing and shows nothing
  }
  return out;
}

function pathOf(header: string): string {
  // "diff --git a/src/x.py b/src/x.py" -> src/x.py
  const m = /^diff --git a\/(.+?) b\/(.+)$/.exec(header);
  return m ? m[2]! : header.replace(/^diff --git /, "");
}

/** Splits unified diff text into files, counting added and removed lines. Text without "diff --git" headers is one file. */
export function parseUnifiedDiff(text: string): CodeDiffFile[] {
  const lines = text.replace(/\r\n/g, "\n").split("\n");
  const git = lines.some((l) => l.startsWith("diff --git "));
  const blocks: string[][] = [];
  lines.forEach((line, n) => {
    // A file starts at its "diff --git" header; without those, at its "---" line that "+++" follows.
    const starts = git ? line.startsWith("diff --git ") : line.startsWith("--- ") && (lines[n + 1] ?? "").startsWith("+++ ");
    if (starts) blocks.push([line]);
    else if (blocks.length) blocks[blocks.length - 1]!.push(line);
    else if (!git && line.startsWith("@@")) blocks.push([line]); // hunks with no file header at all
  });
  return blocks
    .map((block): CodeDiffFile => {
      const head = block[0]!;
      let path = head.startsWith("diff --git ") ? pathOf(head) : "";
      let status: string | null = null;
      for (const l of block) {
        if (HUNK.test(l)) break; // the headers are all before the first hunk
        if (/^new file mode/.test(l)) status = "added";
        else if (/^deleted file mode/.test(l)) status = "deleted";
        else if (/^rename (from|to) /.test(l)) status = "renamed";
        else if (l.startsWith("+++ ") && l !== "+++ /dev/null") path = l.slice(4).replace(/^b\//, "");
        else if (l.startsWith("--- ") && !path && l !== "--- /dev/null") path = l.slice(4).replace(/^a\//, "");
      }
      const body = diffLines(block.join("\n"));
      return {
        path: path || "changes",
        status: status ?? (body.length ? "modified" : null),
        additions: body.filter((l) => l.kind === "add").length,
        deletions: body.filter((l) => l.kind === "del").length,
        patch: block.join("\n"),
      };
    })
    .filter((f) => f.patch.trim() !== "");
}

export interface SideRow {
  hunk?: string;
  left: DiffLine | null;
  right: DiffLine | null;
}

/** Lines in two columns: a run of removed lines sits beside the run of added lines that follows it. */
export function sideBySide(lines: DiffLine[]): SideRow[] {
  const rows: SideRow[] = [];
  let dels: DiffLine[] = [];
  let adds: DiffLine[] = [];
  const flush = () => {
    for (let n = 0; n < Math.max(dels.length, adds.length); n++) rows.push({ left: dels[n] ?? null, right: adds[n] ?? null });
    dels = [];
    adds = [];
  };
  for (const l of lines) {
    if (l.kind === "del") dels.push(l);
    else if (l.kind === "add") adds.push(l);
    else {
      flush();
      if (l.kind === "hunk") rows.push({ hunk: l.text, left: null, right: null });
      else if (l.kind === "ctx") rows.push({ left: l, right: l });
    }
  }
  flush();
  return rows;
}

/** A file on GitHub at the pull request's head commit, from the pull request's address (https://github.com/org/repo/pull/7). */
export function githubFileUrl(prUrl: string | null | undefined, sha: string | null | undefined, path: string): string | null {
  const m = /^(https:\/\/github\.com\/[^/]+\/[^/]+)\/pull\/\d+/.exec(prUrl ?? "");
  if (!m || !sha || !/^[0-9a-f]{7,40}$/i.test(sha)) return null;
  return `${m[1]}/blob/${sha}/${path.split("/").map(encodeURIComponent).join("/")}`;
}

/** The sentence that says why a file changed: the plan's reason for that file, else its approach when the file is one of the affected files. */
export function whyChanged(summary: Record<string, unknown> | null | undefined): (path: string) => string | null {
  const plan = (summary?.plan && typeof summary.plan === "object" ? (summary.plan as Record<string, unknown>) : {}) as Record<string, unknown>;
  const list = (plan.affected_files ?? summary?.affected_files) as unknown;
  const approach = [plan.approach, summary?.approach, typeof summary?.plan === "string" ? summary.plan : null].find((v) => typeof v === "string" && v.trim()) as string | undefined;
  const entries = new Map<string, string | null>();
  if (Array.isArray(list))
    for (const f of list) {
      if (typeof f === "string") entries.set(f, null);
      else if (f && typeof f === "object") {
        const o = f as Record<string, unknown>;
        const path = typeof o.path === "string" ? o.path : null;
        const why = [o.reason, o.why, o.change, o.description].find((v) => typeof v === "string" && v.trim()) as string | undefined;
        if (path) entries.set(path, why?.trim() ?? null);
      }
    }
  const first = approach ? approach.trim().split(/(?<=[.!?])\s/)[0]! : null;
  return (path) => (entries.has(path) ? (entries.get(path) ?? first) : null);
}

const STATUS_TONE: Record<string, "ok" | "bad" | "info" | "neutral"> = { added: "ok", deleted: "bad", renamed: "info" };

function FileBlock({ file, open, onToggle, mode, href, why }: { file: CodeDiffFile; open: boolean; onToggle: (open: boolean) => void; mode: DiffMode; href: string | null; why: string | null }) {
  const lines = diffLines(file.patch);
  const shown = lines.slice(0, MAX_LINES_SHOWN);
  return (
    <details className="diff__file" open={open} onToggle={(e) => onToggle((e.currentTarget as HTMLDetailsElement).open)}>
      <summary>
        <span className="mono diff__path">{file.path}</span>
        {file.status && file.status !== "modified" && <Chip tone={STATUS_TONE[file.status] ?? "neutral"}>{file.status}</Chip>}
        <span className="diff__count">
          <b className="diff__plus">+{file.additions}</b> <b className="diff__minus">−{file.deletions}</b>
        </span>
      </summary>
      {(why || href) && (
        <p className="small diff__why">
          {why && <span>Why: {why} </span>}
          {href && (
            <a href={href} target="_blank" rel="noopener noreferrer">
              Open file on GitHub
            </a>
          )}
        </p>
      )}
      {shown.length && mode === "side" ? (
        <table className="diff__table diff__table--side" aria-label={`Side by side changes in ${file.path}`}>
          <tbody>
            {sideBySide(shown).map((r, n) =>
              r.hunk ? (
                <tr key={n} className="diff__row diff__row--hunk">
                  <td colSpan={4}>{r.hunk}</td>
                </tr>
              ) : (
                <tr key={n} className="diff__row">
                  <td className={`diff__no ${r.left?.kind === "del" ? "diff__row--del" : ""}`} aria-hidden="true">
                    {r.left?.oldNo ?? ""}
                  </td>
                  <td className={`diff__text ${r.left?.kind === "del" ? "diff__row--del" : ""}`}>{r.left?.text ?? ""}</td>
                  <td className={`diff__no ${r.right?.kind === "add" ? "diff__row--add" : ""}`} aria-hidden="true">
                    {r.right?.newNo ?? ""}
                  </td>
                  <td className={`diff__text ${r.right?.kind === "add" ? "diff__row--add" : ""}`}>{r.right?.text ?? ""}</td>
                </tr>
              ),
            )}
          </tbody>
        </table>
      ) : shown.length ? (
        <table className="diff__table" aria-label={`Changes in ${file.path}`}>
          <tbody>
            {shown.map((l, n) => (
              <tr key={n} className={`diff__row diff__row--${l.kind}`}>
                <td className="diff__no" aria-hidden="true">
                  {l.oldNo ?? ""}
                </td>
                <td className="diff__no" aria-hidden="true">
                  {l.newNo ?? ""}
                </td>
                <td className="diff__sign" aria-hidden="true">
                  {l.kind === "add" ? "+" : l.kind === "del" ? "−" : ""}
                </td>
                <td className="diff__text">{l.text || " "}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="hint" style={{ margin: 8 }}>
          No lines to show for this file.
        </p>
      )}
      {lines.length > shown.length && (
        <p className="hint" style={{ margin: 8 }}>
          {lines.length - shown.length} more lines are in the merge request.
        </p>
      )}
    </details>
  );
}

/** The diff of a code fix: how much changed, the files, and each file's lines (all collapsible). */
export type DiffMode = "inline" | "side";

export function DiffViewer({ diff, prUrl, headSha, summary }: { diff: CodeDiff; prUrl?: string | null; headSha?: string | null; summary?: Record<string, unknown> | null }) {
  const [mode, setMode] = useState<DiffMode>("inline");
  const reason = whyChanged(summary);
  const files = diff.files;
  // A file is open unless a person closed it; with many files only the first few start open.
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  const [all, setAll] = useState<boolean | null>(null);
  if (!files.length) return <p className="muted small">No changes yet.</p>;
  const additions = files.reduce((n, f) => n + f.additions, 0);
  const deletions = files.reduce((n, f) => n + f.deletions, 0);
  const isOpen = (f: CodeDiffFile, n: number) => (f.path in toggled ? toggled[f.path]! : all !== null ? all : n < 3);
  const setEvery = (open: boolean) => {
    setAll(open);
    setToggled({});
  };
  return (
    <div className="diff">
      <div className="row small">
        <b>
          {files.length} {files.length === 1 ? "file" : "files"} changed
        </b>
        <b className="diff__plus">+{additions}</b>
        <b className="diff__minus">−{deletions}</b>
        <span className="spacer" />
        <span className="seg" role="group" aria-label="Diff layout">
          <button className={`btn btn--sm ${mode === "inline" ? "is-on" : ""}`} aria-pressed={mode === "inline"} onClick={() => setMode("inline")}>
            Inline
          </button>
          <button className={`btn btn--sm ${mode === "side" ? "is-on" : ""}`} aria-pressed={mode === "side"} onClick={() => setMode("side")}>
            Side by side
          </button>
        </span>
        <button className="btn btn--sm" onClick={() => setEvery(true)}>
          Expand all
        </button>
        <button className="btn btn--sm" onClick={() => setEvery(false)}>
          Collapse all
        </button>
      </div>
      {diff.truncated && <p className="hint">The service cut this diff short; the merge request has all of it.</p>}
      {files.map((f, n) => (
        <FileBlock key={f.path} file={f} mode={mode} href={githubFileUrl(prUrl, headSha, f.path)} why={reason(f.path)} open={isOpen(f, n)} onToggle={(open) => setToggled((t) => (t[f.path] === open ? t : { ...t, [f.path]: open }))} />
      ))}
    </div>
  );
}
