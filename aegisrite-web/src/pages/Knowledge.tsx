/* An application's knowledge, under Catalog (story A-05): the runbooks, manuals and fault documents the agents search,
   kept in the knowledge base. Admins add documents and remove them, with a recent sign-in and a reason. Fault documents
   come with a pack import and with each rule saved here. */

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { addKnowledge, base64Of, fetchKnowledge, removeKnowledge, type KnowledgeDocument } from "../api/catalog";
import { ApiError } from "../api/client";
import { useHere } from "../console";
import { useSession } from "../session";
import { Chip, Failed, Icon, Loading, Since, type Tone, EmptyState } from "../ui/kit";
import { useOverlays } from "../ui/overlays";

const MAX_BYTES = 10 * 1024 * 1024;
const STATUS_TONE: Record<string, Tone> = { indexed: "ok", pending: "info", failed: "bad", dead: "bad", quarantined: "warn", deleted: "neutral" };
const TYPE_NAME: Record<string, string> = { runbook: "Runbook", manual: "Manual", catalog: "Fault document", fix: "Past fix", incident: "Past incident" };

export function Knowledge() {
  const { product } = useHere();
  const { can } = useSession();
  const q = useQuery({ queryKey: ["knowledge", product.key], queryFn: () => fetchKnowledge(product.key), retry: false });
  const down = q.error instanceof ApiError && q.error.code === "KB_UNAVAILABLE";
  return (
    <div className="stack">
      {can.admin && <AddDocument />}
      <section className="panel">
        <div className="panel__head">
          <h2>
            <Icon name="bulb" /> What the agents search for {product.name}
          </h2>
          {q.data && <span className="panel__meta">{q.data.length} documents</span>}
        </div>
        {down ? (
          <div className="banner banner--warn">
            <Icon name="alert" size={18} />
            <div className="banner__body">
              <b>The knowledge base can't be reached.</b> The agents answer from the catalog until it is back. {(q.error as Error).message}
            </div>
          </div>
        ) : q.isError ? (
          <Failed what="the knowledge base's documents" error={q.error} />
        ) : !q.data ? (
          <Loading what="the knowledge base's documents" />
        ) : !q.data.length ? (
          <EmptyState bare icon="bulb" title="Nothing yet.">
            Add {product.name}'s runbooks above, and import its pack file to send its fault documents.
          </EmptyState>
        ) : (
          <div className="tbl-wrap">
            <table className="tbl">
              <thead>
                <tr>
                  <th scope="col">Document</th>
                  <th scope="col">Kind</th>
                  <th scope="col">Status</th>
                  <th scope="col">Passages</th>
                  <th scope="col">Updated</th>
                  <th scope="col" />
                </tr>
              </thead>
              <tbody>
                {q.data.map((d) => (
                  <DocumentRow key={d.document_id} d={d} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}

function DocumentRow({ d }: { d: KnowledgeDocument }) {
  const { product } = useHere();
  const { can, withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const remove = async () => {
    const reason = await ask({
      title: `Remove ${d.title ?? d.external_ref}?`,
      body: "The agents stop finding it. A fault document comes back with the next pack import or save of its rule.",
      reason: "Reason",
      ok: "Remove",
      tone: "bad",
    });
    if (reason === null) return;
    try {
      await withFreshSignIn(() => removeKnowledge(product.key, d.document_id, reason));
      toast("Removed from the knowledge base.", "ok");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      void queries.invalidateQueries({ queryKey: ["knowledge", product.key] });
    }
  };
  const problem = d.quarantine_reason ?? d.last_error;
  return (
    <tr>
      <td>
        <b>{d.title ?? d.external_ref}</b>
        <span className="sub mono">{d.external_ref}</span>
        {problem && <span className="sub">{problem}</span>}
      </td>
      <td className="small">{TYPE_NAME[d.doc_type] ?? d.doc_type}</td>
      <td>
        <Chip tone={STATUS_TONE[d.status] ?? "neutral"}>{d.status === "quarantined" ? "Held: too many secrets" : d.status}</Chip>
      </td>
      <td className="mono small">{d.chunk_count}</td>
      <td className="small">
        <Since iso={d.indexed_at ?? d.updated_at} />
      </td>
      <td className="num">
        {can.admin && (
          <button className="btn btn--sm btn--bad" onClick={() => void remove()}>
            Remove
          </button>
        )}
      </td>
    </tr>
  );
}

function AddDocument() {
  const { product } = useHere();
  const { withFreshSignIn } = useSession();
  const { ask, toast } = useOverlays();
  const queries = useQueryClient();
  const [file, setFile] = useState<File | null>(null);
  const [kind, setKind] = useState<"runbook" | "manual">("runbook");
  const [title, setTitle] = useState("");
  const [busy, setBusy] = useState(false);

  const add = async () => {
    if (!file) return;
    if (file.size > MAX_BYTES) return toast("Files are limited to 10 MB.", "bad");
    const reason = await ask({
      title: `Add ${file.name} to ${product.name}'s knowledge?`,
      body: "The knowledge base redacts it and indexes it for the agents. A document with too many secrets in it is held for review.",
      reason: "Reason",
      ok: "Add",
    });
    if (reason === null) return;
    setBusy(true);
    try {
      const content_base64 = await base64Of(file);
      const done = await withFreshSignIn(() =>
        addKnowledge(product.key, { filename: file.name, content_base64, content_type: file.type || null, doc_type: kind, title: title.trim() || null, reason }),
      );
      toast(done.outcome === "indexed" ? `${file.name} added: ${done.chunks} passages.` : `${file.name}: ${done.outcome}${done.reason ? `, ${done.reason}` : ""}.`, "ok");
      setFile(null);
      setTitle("");
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "bad");
    } finally {
      setBusy(false);
      void queries.invalidateQueries({ queryKey: ["knowledge", product.key] });
    }
  };

  return (
    <section className="panel">
      <div className="panel__head">
        <h2>
          <Icon name="plus" /> Add a document
        </h2>
        <span className="panel__meta">Admin, recent sign-in</span>
      </div>
      <div className="row">
        <input className="ctl" type="file" accept=".md,.txt,.pdf,.docx,.html,.htm" onChange={(e) => setFile(e.target.files?.[0] ?? null)} />
        <select className="ctl" style={{ maxWidth: 140 }} value={kind} onChange={(e) => setKind(e.target.value as "runbook" | "manual")}>
          <option value="runbook">Runbook</option>
          <option value="manual">Manual</option>
        </select>
        <input className="ctl" style={{ maxWidth: 260 }} placeholder="Title (optional)" value={title} maxLength={300} onChange={(e) => setTitle(e.target.value)} />
        <button className="btn btn--sm btn--primary" disabled={!file || busy} onClick={() => void add()}>
          {busy ? "Adding…" : "Add"}
        </button>
      </div>
      <p className="hint" style={{ marginTop: 6 }}>
        Markdown, text, PDF, Word or HTML, up to 10 MB. Headings like <span className="mono">## F01 …</span> tie a runbook's section to its rule.
      </p>
    </section>
  );
}
